"""Permanent Regression Suite: Per-Event Time Attribution, Authoritative Frozen
Event Channels & Re-Evaluation, Unified Per-Line Subject Identity & Factor Scope.

Every expected period, record ID, count, and factor closure value is independently
hand-computed from fixed inputs (NEVER derived from the code under test) and verified
through real `monitoring_scheduler_tick` persistence, fresh-session artifact reads,
single-shot manual diagnosis, and controlled re-evaluation.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.deps import Principal
from app.core.artifact_store import load as load_artifact
from app.data.entities import get_entity_by_key, update_entity
from app.data.semantic_metrics import create_metric, get_metric
from app.db.base import SessionLocal
from app.db.models import Artifact, DataSource
from app.db.models_monitoring import (
    MetricIncident,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
)
from app.main import app as fastapi_app
from app.modeling.analyzer import (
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
from app.monitoring.worker import monitoring_scheduler_tick
from tests.appdb import isolated_sqlite_app_db
from tests.test_modeling_blank_e2e import (
    _build_blank_logistics_70d_db,
    _build_blank_mfg_60d_db,
    _make_docx_bytes,
    _make_xlsx_bytes,
)
from tests.test_modeling_reconciliation_regressions import _register_with_schema
from tests.test_modeling_scope_regressions import (
    _build_double_factory_db,
    _register_teep_metric_and_entity,
)


def _ev_sig(report: dict) -> list[tuple[str | None, str | None, str | None, str | None]]:
    """Extract sorted `(event_type, source_record_id, business_period, rule_version)` tuples."""
    assocs = (report.get("conclusions") or {}).get("evidenced_associations") or []
    return sorted(
        (
            e.get("event_type"),
            e.get("source_record_id"),
            e.get("business_period"),
            e.get("rule_version"),
        )
        for e in assocs
        if isinstance(e, dict) and e.get("kind") == "enriched_event"
    )


async def _schedule_and_run_two_days(
    session: AsyncSession,
    *,
    metric_key: str,
    scope: dict[str, str],
    mutate_between_ticks=None,
) -> tuple[str, dict, dict]:
    """Create a shadow watch, run two real scheduler ticks (Nov 29 warning -> Nov 30 breach),
    optionally mutate live bindings between ticks, and return `(diag_run_id, sealed_report, live_manual_report)`.
    """
    cfg = {
        "scope": dict(scope),
        "grain": "day",
        "timezone": "Asia/Shanghai",
        "baseline": {"kind": "same_weekday_prev_week"},
        "rule": {
            "direction": "down",
            "drop_pp": 3.0,
            "change_unit": "pp",
            "consecutive": 2,
            "recover_pp": 1.0,
            "recover_periods": 2,
        },
        "budget": {"max_queries": 18, "max_depth": 2, "max_hops": 1, "max_llm_calls": 0},
        "schedule": {"cron": "0 8 * * *"},
    }
    w = await create_watch(session, owner="builder", name="Probe Watch", metric_key=metric_key, draft_config=cfg)
    ver = await create_watch_version(session, watch_id=w["id"], expected_revision=w["revision"], config=None, actor="builder")
    await transition_watch_state(session, watch_id=w["id"], expected_revision=ver["watch_revision"], target_state="shadow")
    wr = await session.get(MetricWatch, w["id"])
    assert wr is not None
    wr.next_check_at = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    await session.commit()

    # Tick 1 checks settled 2026-11-29 -> consecutive=1 (warning)
    await monitoring_scheduler_tick(now=datetime(2026, 11, 30, 0, 5, tzinfo=timezone.utc))

    if mutate_between_ticks is not None:
        await mutate_between_ticks(session)

    # Tick 2 checks settled 2026-11-30 -> consecutive=2 (breached + auto-diagnosis sealed)
    await monitoring_scheduler_tick(now=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))

    # Read from a brand-new session to verify true DB + artifact persistence
    async with SessionLocal() as reader:
        obs = (
            await reader.execute(
                select(MetricObservation)
                .where(MetricObservation.watch_id == w["id"])
                .order_by(MetricObservation.period_end)
            )
        ).scalars().all()
        assert len(obs) == 2
        assert obs[-1].period_end == "2026-11-30"
        assert obs[-1].gate_status == "breached"
        assert obs[-1].diagnosis_run_id
        diag_run_id = str(obs[-1].diagnosis_run_id)
        art = (
            await reader.execute(
                select(Artifact).where(
                    Artifact.run_id == diag_run_id,
                    Artifact.kind == "diagnosis_report",
                )
            )
        ).scalars().one()
        sealed = load_artifact(art.id)
        manual = await execute_metric_diagnosis(
            reader,
            DiagnosisRequest(
                metric_key=metric_key,
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope=dict(scope),
                force_drill=True,
                timezone="Asia/Shanghai",
            ),
        )
        await reader.commit()
        return diag_run_id, sealed, manual


# ===========================================================================
# Per-Event Timezone, Explicit Offset, Mixed/Reverse Order, Shift Cutoff
# ===========================================================================


@pytest.mark.asyncio
async def test_event_time_attribution_offset_mixed_reverse_and_equivalent_instants(tmp_path: Path):
    """Verify explicit `-05:00` offset, mixed other-factory naive row in forward/reverse order,
    and equivalent instant representations (`-05:00`, `Z`, `+08:00`, `+09:00`) all produce identical
    business-period attribution (`2026-11-30`) in both scheduled and manual diagnosis.
    """
    # 1) watch/offset: 2026-11-29T18:00:00-05:00 == 2026-11-30 07:00+08:00 (IN)
    #                  2026-11-30T18:00:00-05:00 == 2026-12-01 07:00+08:00 (OUT)
    async with isolated_sqlite_app_db(tmp_path / "offset") as session:
        rows = [
            ("OUT", "2026-11-30T18:00:00-05:00", "F01", "L01", "TYPE_OUT", 40.0, "outside shanghai Nov 30"),
            ("IN", "2026-11-29T18:00:00-05:00", "F01", "L01", "TYPE_IN", 45.0, "inside shanghai Nov 30"),
        ]
        db_path = _build_double_factory_db(tmp_path / "offset", name="offset.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_offset", db_path=db_path)
        eb = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            detail_columns=["duration_min", "summary"],
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_offset", entity_key="evidence_line", event_binding=eb)
        _, sealed, manual = await _schedule_and_run_two_days(
            session, metric_key="evidence_offset", scope={"factory_code": "F01", "line_code": "L01"}
        )
        expected = [("TYPE_IN", "IN", "2026-11-30", "v1")]
        assert _ev_sig(sealed) == expected
        assert _ev_sig(manual) == expected
        # Count must reflect ONLY the 1 in-window record, never the out-of-window record
        assert sealed["conclusions"]["evidenced_associations"][0]["anom_hit_entities"] == 1
        assert "TYPE_OUT" not in sealed["summary_markdown"]

    # 2) watch/mixed vs watch/reverse: unrelated F02/L03 naive row inserted FIRST vs LAST
    #    must produce IDENTICAL scheduled and manual results.
    order_results: list[tuple] = []
    for order_name in ("mixed_first", "mixed_last"):
        sub_dir = tmp_path / order_name
        async with isolated_sqlite_app_db(sub_dir) as session:
            target_rows = [
                ("OUT", "2026-11-30T18:00:00Z", "F01", "L01", "TYPE_OUT", 35.0, "2026-12-01 02:00 CST"),
                ("IN", "2026-11-29T18:00:00Z", "F01", "L01", "TYPE_IN", 42.0, "2026-11-30 02:00 CST"),
            ]
            other_row = ("UNRELATED", "2026-11-28 11:59:00", "F02", "L03", "TYPE_UNRELATED", 15.0, "other plant naive")
            rows = [other_row, *target_rows] if order_name == "mixed_first" else [*target_rows, other_row]
            db_path = _build_double_factory_db(sub_dir, name=f"{order_name}.db", extra_events=rows)
            ds = await _register_with_schema(session, name=f"src_{order_name}", db_path=db_path)
            eb = dict(
                source_id=ds.id,
                source_name=ds.name,
                table_name="equip_events",
                entity_column="line_code",
                scope_columns={"factory_code": "factory_code"},
                parent_scope_columns={"factory_code": "factory_code"},
                timestamp_column="event_ts",
                event_type_column="event_type",
                record_id_column="event_id",
                detail_columns=["duration_min", "summary"],
                event_window_lag_periods=0,
                rule_source="business_confirmed",
                rule_version="v1",
                status="confirmed",
                timezone="Asia/Shanghai",
            )
            await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_mixed", entity_key="evidence_line", event_binding=eb)
            _, sealed, manual = await _schedule_and_run_two_days(
                session, metric_key="evidence_mixed", scope={"factory_code": "F01", "line_code": "L01"}
            )
            expected = [("TYPE_IN", "IN", "2026-11-30", "v1")]
            assert _ev_sig(sealed) == expected
            assert _ev_sig(manual) == expected
            order_results.append((_ev_sig(sealed), _ev_sig(manual)))
    assert order_results[0] == order_results[1]

    # 3) Equivalent instant invariance: -05:00, Z, +08:00, +09:00 all representing 2026-11-30 07:00+08:00
    for idx, ts_repr in enumerate((
        "2026-11-29T18:00:00-05:00",
        "2026-11-29T23:00:00Z",
        "2026-11-30T07:00:00+08:00",
        "2026-11-30T08:00:00+09:00",
    )):
        sub_dir = tmp_path / f"equiv_{idx}"
        async with isolated_sqlite_app_db(sub_dir) as session:
            db_path = _build_double_factory_db(
                sub_dir,
                name="eq.db",
                extra_events=[("EQ1", ts_repr, "F01", "L01", "TYPE_EQ", 30.0, "same instant")],
            )
            ds = await _register_with_schema(session, name=f"src_eq_{idx}", db_path=db_path)
            eb = dict(
                source_id=ds.id,
                source_name=ds.name,
                table_name="equip_events",
                entity_column="line_code",
                scope_columns={"factory_code": "factory_code"},
                parent_scope_columns={"factory_code": "factory_code"},
                timestamp_column="event_ts",
                event_type_column="event_type",
                record_id_column="event_id",
                detail_columns=["summary"],
                event_window_lag_periods=0,
                rule_source="business_confirmed",
                rule_version="v1",
                status="confirmed",
                timezone="Asia/Shanghai",
            )
            await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_eq", entity_key="evidence_line", event_binding=eb)
            rep = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key="evidence_eq",
                    base_period="2026-11-23",
                    target_period="2026-11-30",
                    scope={"factory_code": "F01", "line_code": "L01"},
                    force_drill=True,
                    timezone="Asia/Shanghai",
                ),
            )
            assert _ev_sig(rep) == [("TYPE_EQ", "EQ1", "2026-11-30", "v1")]


@pytest.mark.asyncio
async def test_event_time_attribution_half_open_cutoff_history_and_unparseable(tmp_path: Path):
    """Verify half-open business-day boundaries with night-shift cutoff (08:00),
    offset-aware historical routine pruning, pure date-only values, and unparseable timestamp exclusion.
    """
    async with isolated_sqlite_app_db(tmp_path) as session:
        # business_day_cutoff_hour=8 in Asia/Shanghai -> business day 2026-11-30 is
        # [2026-11-30 08:00:00+08:00, 2026-12-01 08:00:00+08:00)
        # - CUT_PRE:  2026-11-30T07:59:59+08:00 -> business day 2026-11-29 (OUT under lag=0)
        # - CUT_IN1:  2026-11-30T08:00:00+08:00 -> business day 2026-11-30 (IN)
        # - CUT_IN2:  2026-11-30T23:59:00Z      -> 2026-12-01 07:59+08:00 -> business day 2026-11-30 (IN)
        # - CUT_POST: 2026-12-01T00:00:00Z      -> 2026-12-01 08:00+08:00 -> business day 2026-12-01 (OUT!)
        # - BAD_TS:   "NOT_A_TIMESTAMP"         -> unparseable -> excluded & disclosed!
        # - ROUTINE:  occurs on 2026-11-30 (IN) AND on 6 prior days using -05:00 offsets -> pruned as routine!
        rows = [
            ("CUT_PRE", "2026-11-30T07:59:59+08:00", "F01", "L01", "TYPE_PRE", 20.0, "before 08:00 cutoff"),
            ("CUT_IN1", "2026-11-30T08:00:00+08:00", "F01", "L01", "TYPE_SHIFT_START", 25.0, "at 08:00 start"),
            ("CUT_IN2", "2026-11-30T23:59:00Z", "F01", "L01", "TYPE_NIGHT_END", 30.0, "07:59 next morning CST"),
            ("CUT_POST", "2026-12-01T00:00:00Z", "F01", "L01", "TYPE_NEXT_DAY", 35.0, "08:00 next morning CST"),
            ("BAD_1", "NOT_A_TIMESTAMP", "F01", "L01", "TYPE_CORRUPT", 10.0, "corrupt ts"),
            ("RT_TARGET", "2026-11-30T10:00:00+08:00", "F01", "L01", "TYPE_ROUTINE", 5.0, "daily routine"),
        ]
        # Add 6 prior routine days formatted in -05:00 so raw prefix differs from CST business day
        for day_i in range(10, 16):
            rows.append((f"RT_H_{day_i}", f"2026-11-{day_i:02d}T20:00:00-05:00", "F01", "L01", "TYPE_ROUTINE", 5.0, "hist routine"))

        db_path = _build_double_factory_db(tmp_path, name="cutoff.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_cutoff", db_path=db_path)
        eb = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            detail_columns=["summary"],
            event_window_lag_periods=0,
            business_day_cutoff_hour=8,
            rule_source="business_confirmed",
            rule_version="v_cutoff",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_cutoff", entity_key="evidence_line", event_binding=eb)
        rep = await execute_metric_diagnosis(
            session,
            DiagnosisRequest(
                metric_key="evidence_cutoff",
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope={"factory_code": "F01", "line_code": "L01"},
                force_drill=True,
                timezone="Asia/Shanghai",
            ),
        )
        sigs = _ev_sig(rep)
        assert sigs == [
            ("TYPE_NIGHT_END", "CUT_IN2", "2026-11-30", "v_cutoff"),
            ("TYPE_SHIFT_START", "CUT_IN1", "2026-11-30", "v_cutoff"),
        ]
        # Verify unparseable timestamp was excluded and explicitly reported
        l3 = rep["attribution_tree"]["stages"]["l3_topology_events"]
        time_issues = l3.get("event_time_issues") or []
        assert any(int(x.get("unparseable_count") or 0) >= 1 for x in time_issues)


# ===========================================================================
# Complete Authoritative Frozen Event Policy, Dual Streams & Re-Evaluation
# ===========================================================================


@pytest.mark.asyncio
async def test_frozen_event_policy_frozen_filter_add_delete_streams_and_cross_source(tmp_path: Path):
    """Verify v1 watch keeps its exact frozen filter, source list (including 0-binding or
    later-deleted bindings), same-table dual channels, and cross-source same-name tables.
    """
    # 1) watch/filter & history/filter
    async with isolated_sqlite_app_db(tmp_path / "filter") as session:
        rows = [
            ("BEFORE", "2026-11-30 11:00:00", "F01", "L01", "TYPE_BEFORE", 35.0, "before filter"),
            ("AFTER", "2026-11-30 14:00:00", "F01", "L01", "TYPE_AFTER", 35.0, "after filter"),
        ]
        db_path = _build_double_factory_db(tmp_path / "filter", name="filter.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_filter", db_path=db_path)
        eb_v1 = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            detail_columns=["summary"],
            filter_sql="event_type='TYPE_BEFORE'",
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_filter", entity_key="evidence_line", event_binding=eb_v1)

        async def _switch_to_after(s: AsyncSession) -> None:
            ent = await get_entity_by_key(s, "evidence_line")
            assert ent is not None
            await update_entity(
                s,
                ent.id,
                {"event_bindings": [dict(eb_v1, filter_sql="event_type='TYPE_AFTER'", rule_version="v2")]},
                actor="builder",
            )
            await s.commit()

        diag_run_id, sealed, manual = await _schedule_and_run_two_days(
            session,
            metric_key="evidence_filter",
            scope={"factory_code": "F01", "line_code": "L01"},
            mutate_between_ticks=_switch_to_after,
        )
        assert _ev_sig(sealed) == [("TYPE_BEFORE", "BEFORE", "2026-11-30", "v1")]
        assert _ev_sig(manual) == [("TYPE_AFTER", "AFTER", "2026-11-30", "v2")]

        async with SessionLocal() as reader:
            ree_frozen = await reevaluate_diagnosis_report(reader, original_run_id=diag_run_id, use_current_policy=False)
            await reader.commit()
            ree_curr = await reevaluate_diagnosis_report(reader, original_run_id=diag_run_id, use_current_policy=True)
            await reader.commit()
            assert _ev_sig(ree_frozen) == [("TYPE_BEFORE", "BEFORE", "2026-11-30", "v1")]
            assert _ev_sig(ree_curr) == [("TYPE_AFTER", "AFTER", "2026-11-30", "v2")]
            assert ree_frozen["reevaluation_audit"]["policy_mode"] == "frozen_watch_version_policy"
            assert ree_curr["reevaluation_audit"]["policy_mode"] == "current_published_policy"
            assert ree_curr["reevaluation_audit"]["change_attribution"] == "rule_change"
            assert "按原规则对当前数据重新计算" in ree_frozen["reevaluation_audit"]["execution_basis_label"]

    # 2) watch/add & history/add + watch/streams (two channels on same table)
    async with isolated_sqlite_app_db(tmp_path / "add_streams") as session:
        rows = [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 30.0, "primary")]
        db_path = _build_double_factory_db(tmp_path / "add_streams", name="add.db", extra_events=rows)
        with sqlite3.connect(db_path) as conn:
            conn.execute("ALTER TABLE equip_events ADD COLUMN reason_code TEXT")
            conn.execute("UPDATE equip_events SET reason_code = 'SECOND_CHANNEL'")
            conn.execute("CREATE TABLE equip_aux AS SELECT event_id, event_ts, factory_code, line_code, event_type, duration_min, summary FROM equip_events WHERE 0")
            conn.execute(
                "INSERT INTO equip_aux VALUES (?,?,?,?,?,?,?)",
                ("LATER", "2026-11-30 12:00:00", "F01", "L01", "TYPE_LATER", 20.0, "later table"),
            )
            conn.commit()
        ds = await _register_with_schema(session, name="src_add", db_path=db_path)
        eb1 = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            detail_columns=["summary"],
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        eb2 = dict(eb1, event_type_column="reason_code", rule_version="secondary")
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_streams", entity_key="evidence_line", event_binding=eb1)
        ent0 = await get_entity_by_key(session, "evidence_line")
        assert ent0 is not None
        await update_entity(session, ent0.id, {"event_bindings": [eb1, eb2]}, actor="builder")
        await session.commit()

        async def _add_aux_table(s: AsyncSession) -> None:
            ent = await get_entity_by_key(s, "evidence_line")
            assert ent is not None
            await update_entity(
                s,
                ent.id,
                {"event_bindings": [eb1, eb2, dict(eb1, table_name="equip_aux", rule_version="new_stream_v2")]},
                actor="builder",
            )
            await s.commit()

        diag_run_id, sealed, manual = await _schedule_and_run_two_days(
            session,
            metric_key="evidence_streams",
            scope={"factory_code": "F01", "line_code": "L01"},
            mutate_between_ticks=_add_aux_table,
        )
        expected_v1 = [
            ("SECOND_CHANNEL", "GOOD", "2026-11-30", "secondary"),
            ("TYPE_GOOD", "GOOD", "2026-11-30", "v1"),
        ]
        expected_live = sorted(expected_v1 + [("TYPE_LATER", "LATER", "2026-11-30", "new_stream_v2")])
        assert _ev_sig(sealed) == expected_v1
        assert _ev_sig(manual) == expected_live
        # Both channels must have distinct channel identities on associations
        ch_keys = {e.get("channel_key") for e in sealed["conclusions"]["evidenced_associations"]}
        assert len(ch_keys) == 2

        async with SessionLocal() as reader:
            ree_frozen = await reevaluate_diagnosis_report(reader, original_run_id=diag_run_id, use_current_policy=False)
            await reader.commit()
            ree_curr = await reevaluate_diagnosis_report(reader, original_run_id=diag_run_id, use_current_policy=True)
            await reader.commit()
            assert _ev_sig(ree_frozen) == expected_v1
            assert _ev_sig(ree_curr) == expected_live

    # 3) Zero-binding at v1 -> later added binding must NOT leak into v1!
    async with isolated_sqlite_app_db(tmp_path / "zero_at_v1") as session:
        rows = [("LATER0", "2026-11-30 09:00:00", "F01", "L01", "TYPE_ADDED_AFTER", 30.0, "added post-v1")]
        db_path = _build_double_factory_db(tmp_path / "zero_at_v1", name="z.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_zero", db_path=db_path)
        dummy_eb = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            timestamp_column="event_ts",
            event_type_column="event_type",
            status="confirmed",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_zero_eb", entity_key="evidence_line", event_binding=dummy_eb)
        ent_clear = await get_entity_by_key(session, "evidence_line")
        assert ent_clear is not None
        await update_entity(session, ent_clear.id, {"event_bindings": []}, actor="builder")
        await session.commit()

        async def _add_first_binding(s: AsyncSession) -> None:
            ent = await get_entity_by_key(s, "evidence_line")
            assert ent is not None
            await update_entity(
                s,
                ent.id,
                {
                    "event_bindings": [
                        dict(
                            source_id=ds.id,
                            source_name=ds.name,
                            table_name="equip_events",
                            entity_column="line_code",
                            scope_columns={"factory_code": "factory_code"},
                            parent_scope_columns={"factory_code": "factory_code"},
                            timestamp_column="event_ts",
                            event_type_column="event_type",
                            record_id_column="event_id",
                            event_window_lag_periods=0,
                            rule_source="business_confirmed",
                            rule_version="v_late",
                            status="confirmed",
                            timezone="Asia/Shanghai",
                        )
                    ]
                },
                actor="builder",
            )
            await s.commit()

        _, sealed, manual = await _schedule_and_run_two_days(
            session,
            metric_key="evidence_zero_eb",
            scope={"factory_code": "F01", "line_code": "L01"},
            mutate_between_ticks=_add_first_binding,
        )
        assert _ev_sig(sealed) == []
        assert _ev_sig(manual) == [("TYPE_ADDED_AFTER", "LATER0", "2026-11-30", "v_late")]


@pytest.mark.asyncio
async def test_frozen_event_policy_data_backfill_diff_rollback_legacy_snapshot_and_auth(tmp_path: Path):
    """Verify:
    1. Same-type record backfill is detected by record-level diff (`data_backfill_or_revision`);
    2. Rollback to v1 restores full v1 frozen filter/channels;
    3. Legacy incomplete legacy snapshot cannot falsely label live v2 hits as v1;
    4. Permission revocation blocks frozen event source while preserving verified metric numbers;
    5. Single-source consistency across sealed report, follow-up Q&A, and weekly report.
    """
    async with isolated_sqlite_app_db(tmp_path) as session:
        rows = [("EV1", "2026-11-30 10:00:00", "F01", "L01", "TYPE_STOP", 30.0, "stop 1")]
        db_path = _build_double_factory_db(tmp_path, name="audit.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_audit", db_path=db_path)
        eb = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            detail_columns=["summary"],
            filter_sql="event_type='TYPE_STOP'",
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_audit", entity_key="evidence_line", event_binding=eb)
        diag_run_id, sealed, _ = await _schedule_and_run_two_days(
            session, metric_key="evidence_audit", scope={"factory_code": "F01", "line_code": "L01"}
        )
        assert _ev_sig(sealed) == [("TYPE_STOP", "EV1", "2026-11-30", "v1")]

        # Backfill a second record with the EXACT SAME event_type='TYPE_STOP'
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO equip_events VALUES (?,?,?,?,?,?,?)",
                ("EV2", "2026-11-30 15:00:00", "F01", "L01", "TYPE_STOP", 25.0, "backfilled stop 2"),
            )
            conn.commit()

        async with SessionLocal() as reader:
            ree_backfill = await reevaluate_diagnosis_report(reader, original_run_id=diag_run_id, use_current_policy=False)
            await reader.commit()
            diff = ree_backfill["reevaluation_audit"]["diff_summary"]
            assert diff["events_changed"] is True
            assert diff["old_event_types"] == ["TYPE_STOP"]
            assert diff["new_event_types"] == ["TYPE_STOP"]
            assert any(r.get("source_record_id") == "EV2" for r in diff["added_records"])
            assert ree_backfill["reevaluation_audit"]["change_attribution"] == "data_backfill_or_revision"

            # Single-source check: follow-up & weekly report match sealed original (no hallucinated extra types)
            qa = await answer_diagnosis_followup(
                reader,
                report=sealed,
                question="有哪些关联事件和原始记录标识？",
                allow_live_exploration=False,
            )
            assert "EV1" in qa["answer_markdown"]
            assert "EV2" not in qa["answer_markdown"]
            weekly = await build_weekly_report(reader, days=14, metric_key="evidence_audit")
            assert weekly["core_anomalies"]
            assert any("TYPE_STOP" in s for s in weekly["core_anomalies"][0]["event_clues_summary"])

        # Rollback preserves complete v1 frozen filter even after live entity moves to v2
        async with SessionLocal() as s2:
            w_row = (await s2.execute(select(MetricWatch).where(MetricWatch.metric_key == "evidence_audit"))).scalars().one()
            w_audit_id = w_row.id
            w_audit_rev = int(w_row.revision)
            ent = await get_entity_by_key(s2, "evidence_line")
            assert ent is not None
            await update_entity(
                s2,
                ent.id,
                {"event_bindings": [dict(eb, filter_sql="event_type='TYPE_OTHER'", rule_version="v2")]},
                actor="builder",
            )
            await s2.commit()
            v2 = await create_watch_version(s2, watch_id=w_audit_id, expected_revision=w_audit_rev, config=None, actor="builder")
            v3 = await rollback_watch_version(
                s2, watch_id=w_audit_id, expected_revision=v2["watch_revision"], target_version=1, actor="builder"
            )
            v3_pols = list((v3.get("event_policy") or {}).values())
            assert len(v3_pols) == 1
            assert v3_pols[0].get("filter_sql") == "event_type='TYPE_STOP'"
            assert v3_pols[0].get("rule_version") == "v1"

            # Simulate legacy legacy partial snapshot (old key format, no filter_sql, no meta)
            v1_row = (
                await s2.execute(
                    select(MetricWatchVersion).where(
                        MetricWatchVersion.watch_id == w_audit_id,
                        MetricWatchVersion.version == 1,
                    )
                )
            ).scalars().one()
            rc_legacy = dict(v1_row.rule_config or {})
            rc_legacy.pop("_frozen_event_policy_meta", None)
            rc_legacy["_frozen_event_policy"] = {
                "evidence_line::equip_events": {
                    "entity_key": "evidence_line",
                    "table_name": "equip_events",
                    "event_window_lag_periods": 0,
                    "rule_version": "v1",
                }
            }
            v1_row.rule_config = rc_legacy
            await s2.commit()

            ree_legacy = await reevaluate_diagnosis_report(s2, original_run_id=diag_run_id, use_current_policy=False)
            await s2.commit()
            assert ree_legacy["reevaluation_audit"]["reproducibility_status"] == "legacy_incomplete_snapshot"
            assert ree_legacy["reevaluation_audit"]["exact_reproduction_possible"] is False
            # Must NOT mislabel live v2 hits as v1
            assert _ev_sig(ree_legacy) == []

        # Permission revocation on a separate event datasource: metric stays computed, event channel blocked!
        async with isolated_sqlite_app_db(tmp_path / "perm_revoked") as s_perm:
            fact_db = _build_double_factory_db(tmp_path / "perm_revoked", name="fact.db", extra_events=[])
            ev_db = _build_double_factory_db(
                tmp_path / "perm_revoked",
                name="ev.db",
                extra_events=[("SECRET1", "2026-11-30 10:00:00", "F01", "L01", "TYPE_SECRET", 30.0, "secret")],
            )
            ds_fact = await _register_with_schema(s_perm, name="ds_fact", db_path=fact_db)
            ds_ev = await _register_with_schema(s_perm, name="ds_ev", db_path=ev_db)
            eb_cross = dict(
                source_id=ds_ev.id,
                source_name=ds_ev.name,
                table_name="equip_events",
                entity_column="line_code",
                scope_columns={"factory_code": "factory_code"},
                parent_scope_columns={"factory_code": "factory_code"},
                timestamp_column="event_ts",
                event_type_column="event_type",
                record_id_column="event_id",
                event_window_lag_periods=0,
                rule_source="business_confirmed",
                rule_version="v1",
                status="confirmed",
                timezone="Asia/Shanghai",
            )
            await _register_teep_metric_and_entity(
                s_perm, ds=ds_fact, metric_key="evidence_perm", entity_key="evidence_line", event_binding=eb_cross
            )
            run_perm_id, sealed_perm, _ = await _schedule_and_run_two_days(
                s_perm, metric_key="evidence_perm", scope={"factory_code": "F01", "line_code": "L01"}
            )
            assert _ev_sig(sealed_perm) == [("TYPE_SECRET", "SECRET1", "2026-11-30", "v1")]

            # Now restrict a viewer principal to ONLY ds_fact (revoking ds_ev!)
            restricted_user = Principal(username="line_viewer", role="user", verified=True, mode="local")
            async with SessionLocal() as s_rev:
                with (
                    patch("app.api.deps.auth_mode", return_value="local"),
                    patch("app.api.deps.can_read_run", return_value=True),
                    patch("app.auth.chat_policy.restricted_actor", return_value=True),
                    patch("app.monitoring.diagnose.authorized_metric_source_ids", return_value={ds_fact.id}),
                ):
                    ree_rev = await reevaluate_diagnosis_report(
                        s_rev,
                        original_run_id=run_perm_id,
                        principal=restricted_user,
                        use_current_policy=False,
                    )
                    await s_rev.commit()
                    assert _ev_sig(ree_rev) == []
                    assert ree_rev["status"] == "completed"
                    assert ree_rev["delta"] == sealed_perm["delta"]
                    assert ree_rev["reevaluation_audit"]["reproducibility_status"] == "policy_degraded_unavailable"
                    assert any(
                        p.get("code") in ("unauthorized_upstream_skipped", "frozen_source_permission_revoked")
                        for p in ree_rev["conclusions"]["pending_verification"]
                    )


# ===========================================================================
# Unified Subject Identity (factor/AH == factor/AI, Expansion Dedup & Ambiguity)
# ===========================================================================


@pytest.mark.asyncio
async def test_scope_expansion_single_factory_per_line_expansion_ambiguity_and_logistics(tmp_path: Path):
    """Verify:
    1. `factor/AH` (only F01/L02 zero planned on 2026-11-18, all-scope per-line watch)
       computes CLOSED factor contributions for F01/L01 (matching pinned F01 `factor/AI`
       and explicit full-scope diagnosis), while keeping F01/L02 restricted;
    2. Expanding single-factory DB to add F02/L01 does NOT create a duplicate incident for F01/L01,
       and partial scope `{'line_code': 'L01'}` is now refused for ambiguity even if only F01 has data on target date;
    3. Cross-industry Logistics single-region per-warehouse watch gets identical closed factor handling.
    """
    async with isolated_sqlite_app_db(tmp_path / "mfg_ah") as s:
        path = tmp_path / "mfg_ah" / "org.db"
        _build_blank_mfg_60d_db(path)
        # Only F01/L02 has planned_racks = 0 on 2026-11-18; F01/L01 is valid on all dates
        with sqlite3.connect(path) as db:
            db.execute(
                "UPDATE mfg_shift_prod SET planned_racks = 0 "
                "WHERE factory_code = 'F01' AND line_code = 'L02' AND stat_date = '2026-11-18'"
            )
            db.commit()
        mds = await _register_with_schema(s, name="fresh_ah", db_path=path)
        wid = (await create_workspace(s, name="AH", domain_label="制造", source_ids=[mds.id], owner="tester"))["id"]
        specs = [
            [
                "制造部 TEEP。分子为良品模架 good_racks 扣除按生产发生日（prod_date）归属的报废模架 scrap_racks。",
                "分母为按班次理论满载模架 theory_racks_shift，同日多行须按班次预聚合。夜班归入开班日。停机事件需要核实。",
            ],
            ["旧规范：夜班跨零点归入结束日，报废按登记日。全天理论产能直接求和。"],
        ]
        hdr = ["period", "factory_code", "line_code", "expected_value"]
        rows = [
            ["2026-11-18", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L02", 72.22],
            ["2026-11-30", "F01", "L01", 62.22],
            ["2026-11-30", "F01", "L02", 74.44],
        ]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver") as client:
            for i, paras in enumerate(specs):
                r = await client.post(
                    f"/api/modeling/workspaces/{wid}/documents/upload",
                    data={"doc_role": "business_spec"},
                    files={"file": (f"spec{i}.docx", _make_docx_bytes(paras), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                )
                r.raise_for_status()
            r = await client.post(
                f"/api/modeling/workspaces/{wid}/documents/upload",
                data={"doc_role": "reference_answer"},
                files={"file": ("data.xlsx", _make_xlsx_bytes("独立核算", hdr, rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            r.raise_for_status()

        det = await run_workspace_analysis(s, wid, actor="tester")
        for q in det["questions"]:
            await resolve_modeling_question(
                s,
                workspace_id=wid,
                question_id=q["id"],
                action="answer",
                expected_revision=q["revision"],
                actor="tester",
                actor_role="business_user",
                selected_option=q["recommended_option"],
                reason="按生产规范确认",
            )
        await verify_workspace_candidates(s, wid, tolerance_pp=0.05)
        t = await get_workspace_detail(s, wid, include_technical=True)
        primary_key = [c["candidate_key"] for c in t["candidates"] if c["kind"] == "metric"][0]
        sel = [
            c["candidate_key"]
            for c in t["candidates"]
            if c["kind"] in ("metric", "entity", "event_binding", "factor_link")
            and (c["kind"] != "metric" or c["verification_status"] in ("verified", "verified_restricted"))
        ]
        prev = await preview_publish_impact(s, workspace_id=wid, selected_candidate_keys=sel)
        assert prev["can_publish"] is True
        await publish_workspace_candidates(
            s, workspace_id=wid, selected_candidate_keys=sel, expected_revision=t["revision"], request_id="pub_ah", actor="builder"
        )

        # Create ALL-SCOPE per_object watch (factor/AH entrypoint)
        draft_ah = await create_watch_draft_from_modeling(
            s,
            workspace_id=wid,
            candidate_key=primary_key,
            name="AH all per-line",
            scope={},
            explicit_all_scope=True,
            monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True},
            actor="tester",
        )
        w_ah = draft_ah["watch"]["id"]
        await transition_watch_state(s, watch_id=w_ah, target_state="shadow", expected_revision=draft_ah["watch"]["revision"])
        m_ah = await s.get(MetricWatch, w_ah)
        assert m_ah is not None
        m_ah.next_check_at = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        await s.commit()

        await monitoring_scheduler_tick(datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc))
        await monitoring_scheduler_tick(datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc))

        async with SessionLocal() as reader:
            from app.monitoring.subjects import canonical_scope_hash

            incs = (await reader.execute(select(MetricIncident).where(MetricIncident.watch_id == w_ah))).scalars().all()
            assert len(incs) == 1
            inc_l01 = incs[0]
            assert inc_l01.scope_hash == canonical_scope_hash({"factory_code": "F01", "line_code": "L01"})
            obs_l01 = (
                await reader.execute(
                    select(MetricObservation)
                    .where(MetricObservation.watch_id == w_ah, MetricObservation.scope_hash == inc_l01.scope_hash)
                    .order_by(MetricObservation.period_end.desc())
                )
            ).scalars().first()
            assert obs_l01 is not None
            assert obs_l01.scope_payload == {"factory_code": "F01", "line_code": "L01"}
            art = (
                await reader.execute(
                    select(Artifact).where(Artifact.run_id == inc_l01.latest_diagnosis_run_id, Artifact.kind == "diagnosis_report")
                )
            ).scalars().one()
            rep_ah = load_artifact(art.id)
            assert rep_ah["factor_decomposition"]["performed"] is True
            assert rep_ah["factor_decomposition"]["status"] == "closed"
            assert rep_ah["factor_decomposition"]["closure_verified"] is True

            # Verify manual diagnosis matches for BOTH partial single-factory `{'line_code': 'L01'}`
            # and full `{'factory_code': 'F01', 'line_code': 'L01'}`, while L02 stays restricted!
            man_l01_partial = await execute_metric_diagnosis(
                reader,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"line_code": "L01"}, force_drill=True),
            )
            man_l01_full = await execute_metric_diagnosis(
                reader,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"factory_code": "F01", "line_code": "L01"}, force_drill=True),
            )
            man_l02_full = await execute_metric_diagnosis(
                reader,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"factory_code": "F01", "line_code": "L02"}, force_drill=True),
            )
            man_l02_partial = await execute_metric_diagnosis(
                reader,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"line_code": "L02"}, force_drill=True),
            )
            await reader.commit()
            assert man_l01_partial["factor_decomposition"]["performed"] is True
            assert man_l01_partial["factor_decomposition"]["status"] == "closed"
            assert man_l01_full["factor_decomposition"]["performed"] is True
            assert man_l02_full["factor_decomposition"]["performed"] is False
            assert man_l02_full["factor_decomposition"]["status"] == "factor_scope_restricted"
            assert man_l02_partial["factor_decomposition"]["performed"] is False
            assert man_l02_partial["factor_decomposition"]["status"] == "factor_scope_restricted"

        # Now EXPAND the single-factory database to add a second factory F02 with same-name L01 on a historical date only!
        with sqlite3.connect(path) as db:
            db.execute(
                "INSERT INTO mfg_shift_prod "
                "(stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
                "VALUES ('2026-11-10', 'F02', 'L01', 'DAY', '2026-11-10 08:00:00', '2026-11-10 20:00:00', 67.0, 80.0, 90.0, 180.0)"
            )
            db.commit()

        # Run another scheduled check on 2026-12-01 (next day) -> F01/L01 must NOT spawn a duplicate incident!
        await monitoring_scheduler_tick(datetime(2026, 12, 2, 4, 0, tzinfo=timezone.utc))
        async with SessionLocal() as reader2:
            incs_after = (await reader2.execute(select(MetricIncident).where(MetricIncident.watch_id == w_ah))).scalars().all()
            f01_l01_incs = [i for i in incs_after if i.scope_hash == inc_l01.scope_hash]
            assert len(f01_l01_incs) == 1
            assert f01_l01_incs[0].id == inc_l01.id

            # Partial scope `{'line_code': 'L01'}` is NOW ambiguous across the full table (even though F02 has NO row on 2026-11-30!)
            man_ambig = await execute_metric_diagnosis(
                reader2,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"line_code": "L01"}, force_drill=True),
            )
            await reader2.commit()
            assert man_ambig["factor_decomposition"]["performed"] is False
            assert man_ambig["factor_decomposition"]["status"] in ("factor_scope_ambiguous_parent", "factor_scope_unverified")

            # Explicit full scope `{'factory_code': 'F01', 'line_code': 'L01'}` STILL works cleanly!
            man_explicit = await execute_metric_diagnosis(
                reader2,
                DiagnosisRequest(metric_key=primary_key, base_period="2026-11-23", target_period="2026-11-30", scope={"factory_code": "F01", "line_code": "L01"}, force_drill=True),
            )
            await reader2.commit()
            assert man_explicit["factor_decomposition"]["performed"] is True
            assert man_explicit["factor_decomposition"]["status"] == "closed"

    # Cross-industry check: Logistics single-region (`EAST`) per-warehouse with `WH02` restricted -> `WH01` closed!
    async with isolated_sqlite_app_db(tmp_path / "log_ah") as s_log:
        lpath = tmp_path / "log_ah" / "log.db"
        _build_blank_logistics_70d_db(lpath)
        with sqlite3.connect(lpath) as db:
            # Make single region EAST and zero-denominator on WH02 on 2026-11-18
            db.execute("UPDATE wh_orders_daily SET region_code = 'EAST'")
            db.execute("UPDATE wh_orders_daily SET dispatched_on_time = 0 WHERE warehouse_code = 'WH02' AND order_date = '2026-11-18'")
            db.commit()
        lds = await _register_with_schema(s_log, name="log_ah", db_path=lpath)
        await create_metric(
            s_log,
            {
                "key": "log_sla_f1",
                "name": "及时发运率",
                "unit": "%",
                "source_id": lds.id,
                "calc_mode": "expression",
                "table_name": "wh_orders_daily",
                "sql_expression": "ROUND(SUM(dispatched_on_time)*100.0/NULLIF(SUM(total_orders),0), 2)",
                "date_column": "order_date",
                "dimensions": [
                    {"key": "region_code", "label": "大区", "column": "region_code"},
                    {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code"},
                ],
                "status": "enabled",
            },
            actor="tester",
        )
        await create_metric(
            s_log,
            {
                "key": "log_sla_f2",
                "name": "签收准时率",
                "unit": "%",
                "source_id": lds.id,
                "calc_mode": "expression",
                "table_name": "wh_orders_daily",
                "sql_expression": "ROUND(SUM(delivered_on_time)*100.0/NULLIF(SUM(dispatched_on_time),0), 2)",
                "date_column": "order_date",
                "dimensions": [
                    {"key": "region_code", "label": "大区", "column": "region_code"},
                    {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code"},
                ],
                "status": "enabled",
            },
            actor="tester",
        )
        app_scope = {
            "scope_mode": "restricted",
            "verified_scopes": [{"scope": {"region_code": "EAST", "warehouse_code": "WH01"}, "scope_label": "EAST/WH01"}],
            "excluded_scopes": [{"scope": {"region_code": "EAST", "warehouse_code": "WH02"}, "scope_label": "EAST/WH02", "reason": "2026-11-18 分母为 0"}],
            "rollup_closure_verified": False,
        }
        await create_metric(
            s_log,
            {
                "key": "log_sla_root",
                "name": "订单准时履约率",
                "unit": "%",
                "source_id": lds.id,
                "calc_mode": "expression",
                "table_name": "wh_orders_daily",
                "sql_expression": "ROUND(SUM(delivered_on_time)*100.0/NULLIF(SUM(total_orders),0), 2)",
                "date_column": "order_date",
                "dimensions": [
                    {"key": "region_code", "label": "大区", "column": "region_code"},
                    {"key": "warehouse_code", "label": "仓库", "column": "warehouse_code"},
                ],
                "links": [
                    {"kind": "factor", "target_metric_key": "log_sla_f1", "role": "multiplier", "status": "confirmed", "applicable_scope": app_scope},
                    {"kind": "factor", "target_metric_key": "log_sla_f2", "role": "multiplier", "status": "confirmed", "applicable_scope": app_scope},
                ],
                "status": "enabled",
            },
            actor="tester",
        )
        await s_log.commit()
        rep_wh1 = await execute_metric_diagnosis(
            s_log,
            DiagnosisRequest(metric_key="log_sla_root", base_period="2026-11-23", target_period="2026-11-30", scope={"warehouse_code": "WH01"}, force_drill=True),
        )
        rep_wh2 = await execute_metric_diagnosis(
            s_log,
            DiagnosisRequest(metric_key="log_sla_root", base_period="2026-11-23", target_period="2026-11-30", scope={"warehouse_code": "WH02"}, force_drill=True),
        )
        assert rep_wh1["factor_decomposition"]["performed"] is True
        assert rep_wh1["factor_decomposition"]["status"] == "closed"
        assert rep_wh2["factor_decomposition"]["performed"] is False
        assert rep_wh2["factor_decomposition"]["status"] == "factor_scope_restricted"


@pytest.mark.asyncio
async def test_evidence_runtime_snapshot_compatibility_and_min_disclosure(tmp_path: Path, monkeypatch):
    """Ensure changes preserve `/api/monitoring/runtime-snapshot` schema, RBAC, and zero-leakage."""
    async with isolated_sqlite_app_db(tmp_path) as session:
        rows = [("PRIVATE_EV_99", "2026-11-29T18:00:00-05:00", "F01", "L01", "PRIVATE_FAULT_CODE", 45.0, "secret summary")]
        db_path = _build_double_factory_db(tmp_path, name="snap.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_secret_snap", db_path=db_path)
        eb = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            filter_sql="event_type='PRIVATE_FAULT_CODE'",
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_snap", entity_key="evidence_line", event_binding=eb)
        await _schedule_and_run_two_days(session, metric_key="evidence_snap", scope={"factory_code": "F01", "line_code": "L01"})

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver") as client:
            res = await client.get("/api/monitoring/runtime-snapshot", params={"days": 7})
            assert res.status_code == 200
            assert res.headers.get("cache-control") == "no-store"
            body = res.json()
            assert body["format"] == "agentlab.monitoring.v1"
            for secret in ("PRIVATE_EV_99", "PRIVATE_FAULT_CODE", "src_secret_snap", "secret summary", "evidence_snap"):
                assert secret not in res.text

            # Non-admin still rejected with 403
            monkeypatch.setattr(
                deps,
                "current_principal",
                lambda: Principal(username="biz", role="user", verified=True, mode="local"),
            )
            res_forb = await client.get("/api/monitoring/runtime-snapshot")
            assert res_forb.status_code == 403


@pytest.mark.asyncio
async def test_event_time_attribution_date_only_stored_tz_cross_year_and_strict_tz_contract(tmp_path: Path):
    """Verify date-only strings, explicit `stored_timezone='UTC'` for naive values, cross-year
    UTC->Shanghai rollover (`2025-12-31T20:00:00Z` -> `2026-01-01`), and `require_offset_or_stored_tz`
    refusing ambiguous naive timestamps.
    """
    # 1) Pure date-only + explicit stored_timezone='UTC' + require_offset_or_stored_tz
    async with isolated_sqlite_app_db(tmp_path / "ts_contracts") as session:
        rows = [
            ("D_ONLY", "2026-11-30", "F01", "L01", "TYPE_DATE_ONLY", 20.0, "pure date"),
            ("NAIVE_UTC_IN", "2026-11-29 18:00:00", "F01", "L01", "TYPE_NAIVE_UTC_IN", 25.0, "naive stored in UTC -> Nov 30 02:00 CST"),
            ("NAIVE_UTC_OUT", "2026-11-30 18:00:00", "F01", "L01", "TYPE_NAIVE_UTC_OUT", 25.0, "naive stored in UTC -> Dec 01 02:00 CST"),
        ]
        db_path = _build_double_factory_db(tmp_path / "ts_contracts", name="tsc.db", extra_events=rows)
        ds = await _register_with_schema(session, name="src_tsc", db_path=db_path)
        eb_utc = dict(
            source_id=ds.id,
            source_name=ds.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            event_window_lag_periods=0,
            stored_timezone="UTC",
            rule_source="business_confirmed",
            rule_version="v_stored_utc",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        await _register_teep_metric_and_entity(session, ds=ds, metric_key="evidence_tsc", entity_key="evidence_line", event_binding=eb_utc)
        rep = await execute_metric_diagnosis(
            session,
            DiagnosisRequest(
                metric_key="evidence_tsc",
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope={"factory_code": "F01", "line_code": "L01"},
                force_drill=True,
                timezone="Asia/Shanghai",
            ),
        )
        assert _ev_sig(rep) == [
            ("TYPE_DATE_ONLY", "D_ONLY", "2026-11-30", "v_stored_utc"),
            ("TYPE_NAIVE_UTC_IN", "NAIVE_UTC_IN", "2026-11-30", "v_stored_utc"),
        ]

        # Switch to strict contract `require_offset_or_stored_tz` WITHOUT `stored_timezone` -> naive rows blocked & disclosed!
        ent = await get_entity_by_key(session, "evidence_line")
        assert ent is not None
        await update_entity(
            session,
            ent.id,
            {
                "event_bindings": [
                    dict(eb_utc, stored_timezone="", timestamp_kind="require_offset_or_stored_tz", rule_version="v_strict")
                ]
            },
            actor="builder",
        )
        await session.commit()
        rep_strict = await execute_metric_diagnosis(
            session,
            DiagnosisRequest(
                metric_key="evidence_tsc",
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope={"factory_code": "F01", "line_code": "L01"},
                force_drill=True,
                timezone="Asia/Shanghai",
            ),
        )
        # Only pure date-only passes; naive timestamps without confirmed stored_timezone are excluded & disclosed
        assert _ev_sig(rep_strict) == [("TYPE_DATE_ONLY", "D_ONLY", "2026-11-30", "v_strict")]
        issues = rep_strict["attribution_tree"]["stages"]["l3_topology_events"].get("event_time_issues") or []
        assert any(int(x.get("ambiguous_timezone_count") or 0) >= 2 for x in issues)

    # 2) Direct unit check on cross-year UTC rollover (`2025-12-31T20:00:00Z` -> `2026-01-01` Asia/Shanghai)
    from agentlab_harness.attribution import _compute_event_window_spec, _is_event_time_in_window, _resolve_event_timestamp

    win_ny = _compute_event_window_spec(
        '"event_ts"', target_period="2026-01-01", grain="day", lag_periods=0, timezone_name="Asia/Shanghai"
    )
    r_in_ny = _resolve_event_timestamp("2025-12-31T20:00:00Z", grain="day", timezone_name="Asia/Shanghai")
    r_out_ny = _resolve_event_timestamp("2025-12-31T15:59:59Z", grain="day", timezone_name="Asia/Shanghai")
    r_out_next = _resolve_event_timestamp("2026-01-01T16:00:00Z", grain="day", timezone_name="Asia/Shanghai")
    assert r_in_ny.business_period == "2026-01-01" and _is_event_time_in_window(r_in_ny, win_ny) is True
    assert r_out_ny.business_period == "2025-12-31" and _is_event_time_in_window(r_out_ny, win_ny) is False
    assert r_out_next.business_period == "2026-01-02" and _is_event_time_in_window(r_out_next, win_ny) is False


@pytest.mark.asyncio
async def test_frozen_event_policy_deleted_binding_cross_source_same_table_and_concurrent_reeval(tmp_path: Path):
    """Verify:
    1. Deleting a live event binding after v1 freeze still allows v1 scheduled/reeval reproduction;
    2. Two DIFFERENT datasources sharing the SAME table name `equip_events` stay distinct in frozen policy;
    3. Concurrent re-evaluations keep original sealed artifact 100% immutable.
    """
    async with isolated_sqlite_app_db(tmp_path) as session:
        db_a = _build_double_factory_db(
            tmp_path,
            name="src_a.db",
            extra_events=[("EV_A", "2026-11-30 10:00:00", "F01", "L01", "TYPE_SRC_A", 30.0, "from source A")],
        )
        db_b = _build_double_factory_db(
            tmp_path,
            name="src_b.db",
            extra_events=[("EV_B", "2026-11-30 11:00:00", "F01", "L01", "TYPE_SRC_B", 25.0, "from source B")],
        )
        ds_a = await _register_with_schema(session, name="ds_same_a", db_path=db_a)
        ds_b = await _register_with_schema(session, name="ds_same_b", db_path=db_b)
        eb_a = dict(
            source_id=ds_a.id,
            source_name=ds_a.name,
            table_name="equip_events",
            entity_column="line_code",
            scope_columns={"factory_code": "factory_code"},
            parent_scope_columns={"factory_code": "factory_code"},
            timestamp_column="event_ts",
            event_type_column="event_type",
            record_id_column="event_id",
            event_window_lag_periods=0,
            rule_source="business_confirmed",
            rule_version="v1_a",
            status="confirmed",
            timezone="Asia/Shanghai",
        )
        eb_b = dict(eb_a, source_id=ds_b.id, source_name=ds_b.name, rule_version="v1_b")
        await _register_teep_metric_and_entity(session, ds=ds_a, metric_key="evidence_xsrc", entity_key="evidence_line", event_binding=eb_a)
        ent0 = await get_entity_by_key(session, "evidence_line")
        assert ent0 is not None
        await update_entity(session, ent0.id, {"event_bindings": [eb_a, eb_b]}, actor="builder")
        await session.commit()

        # Delete ALL live event bindings between tick 1 and tick 2!
        async def _delete_all_live_bindings(s: AsyncSession) -> None:
            ent = await get_entity_by_key(s, "evidence_line")
            assert ent is not None
            await update_entity(s, ent.id, {"event_bindings": []}, actor="builder")
            await s.commit()

        diag_run_id, sealed, manual = await _schedule_and_run_two_days(
            session,
            metric_key="evidence_xsrc",
            scope={"factory_code": "F01", "line_code": "L01"},
            mutate_between_ticks=_delete_all_live_bindings,
        )
        expected_both = [
            ("TYPE_SRC_A", "EV_A", "2026-11-30", "v1_a"),
            ("TYPE_SRC_B", "EV_B", "2026-11-30", "v1_b"),
        ]
        assert _ev_sig(sealed) == expected_both
        assert _ev_sig(manual) == []

        # Concurrent re-evaluations (one frozen, one current) preserve original artifact untouched
        async def _run_one(use_curr: bool) -> dict:
            async with SessionLocal() as s_conc:
                out = await reevaluate_diagnosis_report(
                    s_conc, original_run_id=diag_run_id, use_current_policy=use_curr
                )
                await s_conc.commit()
                return out

        r_frozen, r_curr = await asyncio.gather(_run_one(False), _run_one(True))
        assert _ev_sig(r_frozen) == expected_both
        assert _ev_sig(r_curr) == []
        assert r_frozen["diagnosis_run_id"] != r_curr["diagnosis_run_id"]
        assert r_frozen["diagnosis_run_id"] != diag_run_id
        # Original artifact 100% preserved
        async with SessionLocal() as s_chk:
            orig_art = (
                await s_chk.execute(
                    select(Artifact).where(Artifact.run_id == diag_run_id, Artifact.kind == "diagnosis_report")
                )
            ).scalars().one()
            assert _ev_sig(load_artifact(orig_art.id)) == expected_both
