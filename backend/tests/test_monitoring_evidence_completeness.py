"""Permanent Regression Suite: Event-Evidence Completeness, Bounded Pagination,
Zero-History Honesty, Tie-Order Invariance & Budget-Exhausted Disclosure.

All expected periods, record IDs, counts, and historical rates are hand-computed from
fixed synthetic inputs (ZERO dependency on `outputs/`, temp paths, or code-under-test).
Covers every scenario from the independent review plus budget-exhausted negative
cases, SQL-limit-before-executor-cap, keyless ties, and cross-surface consistency
(sealed report, summary markdown, weekly report, follow-up Q&A, runtime snapshot).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.core.artifact_store import load as load_artifact
from app.data.guard import QueryLimits
from app.db.base import SessionLocal
from app.db.models import Artifact
from app.db.models_monitoring import MetricObservation, MetricWatch
from app.main import app as fastapi_app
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
    transition_watch_state,
)
from app.monitoring.worker import monitoring_scheduler_tick
from tests.appdb import isolated_sqlite_app_db
from tests.test_modeling_reconciliation_regressions import _register_with_schema
from tests.test_modeling_scope_regressions import (
    _build_double_factory_db,
    _register_teep_metric_and_entity,
)


def _ev_tuples(report: dict) -> list[tuple[str | None, str | None, str | None, str | None, int | None]]:
    """Extract sorted `(event_type, source_record_id, business_period, rule_version, anom_event_rows)`."""
    assocs = (report.get("conclusions") or {}).get("evidenced_associations") or []
    return sorted(
        (
            e.get("event_type"),
            e.get("source_record_id"),
            e.get("business_period"),
            e.get("rule_version"),
            e.get("anom_event_rows"),
        )
        for e in assocs
        if isinstance(e, dict) and e.get("kind") == "enriched_event"
    )


async def _run_scheduled_and_manual(
    session: AsyncSession,
    *,
    tmp_sub: Path,
    name: str,
    rows: list[tuple],
    record_id_column: str | None = "event_id",
) -> tuple[str, str, dict, dict, list[dict]]:
    """Build isolated DB with given event rows, execute two real scheduler ticks
    (Nov 29 warning -> Nov 30 breach), read sealed report & query snapshots from a fresh
    session, and also execute manual diagnosis for direct comparison.
    """
    db_path = _build_double_factory_db(tmp_sub, name=f"{name}.db", extra_events=rows)
    ds = await _register_with_schema(session, name=f"src_{name}", db_path=db_path)
    eb = dict(
        source_id=ds.id,
        source_name=ds.name,
        table_name="equip_events",
        entity_column="line_code",
        scope_columns={"factory_code": "factory_code"},
        parent_scope_columns={"factory_code": "factory_code"},
        timestamp_column="event_ts",
        event_type_column="event_type",
        record_id_column=record_id_column or "",
        detail_columns=["duration_min", "summary"],
        event_window_lag_periods=0,
        rule_source="business_confirmed",
        rule_version="v1",
        status="confirmed",
        timezone="Asia/Shanghai",
    )
    mkey = f"m60c_{name}"
    await _register_teep_metric_and_entity(
        session,
        ds=ds,
        metric_key=mkey,
        entity_key=f"line_{name}",
        event_binding=eb,
    )
    scope = {"factory_code": "F01", "line_code": "L01"}
    cfg = {
        "scope": scope,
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
    w = await create_watch(session, owner="builder", name=f"Watch {name}", metric_key=mkey, draft_config=cfg)
    ver = await create_watch_version(session, watch_id=w["id"], expected_revision=w["revision"], config=None, actor="builder")
    await transition_watch_state(session, watch_id=w["id"], expected_revision=ver["watch_revision"], target_state="shadow")
    wr = await session.get(MetricWatch, w["id"])
    assert wr is not None
    wr.next_check_at = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    await session.commit()

    await monitoring_scheduler_tick(now=datetime(2026, 11, 30, 0, 5, tzinfo=timezone.utc))
    await monitoring_scheduler_tick(now=datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc))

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
        run_id = str(obs[-1].diagnosis_run_id)
        art = (
            await reader.execute(
                select(Artifact).where(Artifact.run_id == run_id, Artifact.kind == "diagnosis_report")
            )
        ).scalars().one()
        sealed = load_artifact(art.id)
        q_snaps = []
        for qref in (
            await reader.execute(
                select(Artifact).where(Artifact.run_id == run_id, Artifact.kind == "query_snapshot")
            )
        ).scalars().all():
            q_obj = load_artifact(qref.id)
            if "equip_events" in str(q_obj.get("sql", "")):
                q_snaps.append(q_obj)
        manual = await execute_metric_diagnosis(
            reader,
            DiagnosisRequest(
                metric_key=mkey,
                base_period="2026-11-23",
                target_period="2026-11-30",
                scope=scope,
                force_drill=True,
                timezone="Asia/Shanghai",
            ),
        )
        await reader.commit()
        return run_id, str(art.id), sealed, manual, q_snaps


@pytest.mark.asyncio
async def test_evidence_completeness_01_offset_under_over_over2001_bytes_and_zero_history(tmp_path: Path):
    """Covers `offset`, `under` (exact 1,000), `over` (1,001), `over_2001`, `bytes` (wide details),
    and `zero` (0 historical periods -> MUST keep real current-day record and NEVER output 0/0 -> 0.0%).
    """
    cases = {
        "offset": (
            [
                ("OUT", "2026-11-30T18:00:00-05:00", "F01", "L01", "TYPE_OUT", 35.0, "probe OUT"),
                ("IN", "2026-11-29T18:00:00-05:00", "F01", "L01", "TYPE_IN", 35.0, "probe IN"),
            ],
            [("TYPE_IN", "IN", "2026-11-30", "v1", 1)],
        ),
        "under": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")]
            + [(f"N-{i:04d}", "2026-12-01 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise") for i in range(999)],
            [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)],
        ),
        "over": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")]
            + [(f"N-{i:04d}", "2026-12-01 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise") for i in range(1000)],
            [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)],
        ),
        "over_2001": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")]
            + [(f"N-{i:04d}", "2026-12-01 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise") for i in range(2001)],
            [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)],
        ),
        "bytes": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD detail")]
            + [(f"B-{i:04d}", "2026-12-01 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "Z" * 4000) for i in range(300)],
            [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)],
        ),
        "zero": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")],
            [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)],
        ),
    }

    for cname, (rows, expected) in cases.items():
        sub = tmp_path / cname
        async with isolated_sqlite_app_db(sub) as session:
            run_id, orig_art_id, sealed, manual, q_snaps = await _run_scheduled_and_manual(
                session, tmp_sub=sub, name=cname, rows=rows
            )
            assert _ev_tuples(sealed) == expected, f"{cname}: sealed mismatch {_ev_tuples(sealed)}"
            assert _ev_tuples(manual) == expected, f"{cname}: manual mismatch {_ev_tuples(manual)}"
            assert all(not bool(q.get("truncated")) for q in q_snaps), f"{cname}: unexpected truncated query snapshot"

            # Zero-history honesty: NEVER compute 0/0 -> 0.0%
            ev0 = sealed["conclusions"]["evidenced_associations"][0]
            shb = ev0.get("self_history_basis") or {}
            assert shb.get("total_periods") == 0, f"{cname}: expected 0 history periods"
            assert shb.get("hist_rate") is None, f"{cname}: 0/0 must NOT produce hist_rate={shb.get('hist_rate')}"
            assert shb.get("history_status") == "no_history_baseline"
            assert "历史发生率 0.0%" not in str(shb.get("summary") or "")
            assert "历史发生率 0.0%" not in str(ev0.get("claim") or "")
            assert "历史发生率 0.0%" not in str(sealed.get("summary_markdown") or "")
            assert "无法估计历史发生率" in str(shb.get("summary") or "")

            if cname == "bytes":
                # Verify Step-2 sample detail was still fetched cleanly for the target row!
                srows = ev0.get("sample_rows") or []
                assert srows and srows[0].get("summary") == "probe GOOD detail"

            if cname == "over":
                # Verify frozen and current re-evaluations both match & preserve sealed artifact untouched!
                orig_hash = sealed["manifest_hash"]
                async with SessionLocal() as reeval_sess:
                    re_frozen = await reevaluate_diagnosis_report(
                        reeval_sess, original_run_id=run_id, use_current_policy=False
                    )
                    await reeval_sess.commit()
                    re_curr = await reevaluate_diagnosis_report(
                        reeval_sess, original_run_id=run_id, use_current_policy=True
                    )
                    await reeval_sess.commit()
                    assert _ev_tuples(re_frozen) == expected
                    assert _ev_tuples(re_curr) == expected
                    assert load_artifact(orig_art_id)["manifest_hash"] == orig_hash


@pytest.mark.asyncio
async def test_evidence_completeness_02_same_day_and_tie_timestamp_order_invariance(tmp_path: Path):
    """Covers `same` (target GOOD + 1,000 later same-day rows), `tie_first` vs `tie_last`
    (with primary key), AND keyless `tie_first_nokey` vs `tie_last_nokey` (no primary key).
    """
    # 1) same: both TYPE_GOOD (1) and ROUTINE_CALIBRATION (1000) MUST be captured
    sub_same = tmp_path / "same"
    async with isolated_sqlite_app_db(sub_same) as session:
        rows_same = [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")] + [
            (f"N-{i:04d}", "2026-11-30 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise")
            for i in range(1000)
        ]
        _, _, sealed, manual, _ = await _run_scheduled_and_manual(
            session, tmp_sub=sub_same, name="same", rows=rows_same
        )
        expected_same = sorted([
            ("ROUTINE_CALIBRATION", "N-0999", "2026-11-30", "v1", 1000),
            ("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1),
        ])
        assert _ev_tuples(sealed) == expected_same
        assert _ev_tuples(manual) == expected_same

    # 2) tie_first vs tie_last (WITH record_id_column)
    tie_results: dict[str, list] = {}
    for order in ("tie_first", "tie_last"):
        sub = tmp_path / order
        async with isolated_sqlite_app_db(sub) as session:
            rows = [
                (f"T-{i:04d}", "2026-11-30 09:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise")
                for i in range(1000)
            ]
            good = ("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")
            rows.insert(0 if order == "tie_first" else len(rows), good)
            _, _, sealed, manual, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub, name=order, rows=rows
            )
            assert _ev_tuples(sealed) == _ev_tuples(manual)
            tie_results[order] = _ev_tuples(sealed)

    expected_tie = sorted([
        ("ROUTINE_CALIBRATION", "T-0999", "2026-11-30", "v1", 1000),
        ("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1),
    ])
    assert tie_results["tie_first"] == expected_tie
    assert tie_results["tie_last"] == expected_tie

    # 3) keyless tie_first vs tie_last (NO record_id_column: table without event_id)
    keyless_results: dict[str, list] = {}
    for order in ("tie_nokey_first", "tie_nokey_last"):
        sub = tmp_path / order
        async with isolated_sqlite_app_db(sub) as session:
            rows = [
                (f"T-{i:04d}", "2026-11-30 09:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise")
                for i in range(1000)
            ]
            good = ("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")
            rows.insert(0 if order == "tie_nokey_first" else len(rows), good)
            # Strip event_id column from equip_events in DB to exercise truly keyless table!
            db_path = _build_double_factory_db(sub, name=f"{order}.db", extra_events=rows)
            import sqlite3

            con = sqlite3.connect(db_path)
            con.execute(
                "CREATE TABLE equip_events_nokey AS SELECT event_ts, factory_code, line_code, event_type, duration_min, summary FROM equip_events"
            )
            con.execute("DROP TABLE equip_events")
            con.execute("ALTER TABLE equip_events_nokey RENAME TO equip_events")
            con.commit()
            con.close()

            ds = await _register_with_schema(session, name=f"src_{order}", db_path=db_path)
            eb = dict(
                source_id=ds.id,
                source_name=ds.name,
                table_name="equip_events",
                entity_column="line_code",
                scope_columns={"factory_code": "factory_code"},
                parent_scope_columns={"factory_code": "factory_code"},
                timestamp_column="event_ts",
                event_type_column="event_type",
                detail_columns=["duration_min", "summary"],
                event_window_lag_periods=0,
                rule_source="business_confirmed",
                rule_version="v1",
                status="confirmed",
                timezone="Asia/Shanghai",
            )
            mkey = f"m60c_{order}"
            await _register_teep_metric_and_entity(
                session, ds=ds, metric_key=mkey, entity_key=f"line_{order}", event_binding=eb
            )
            rep = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=mkey,
                    base_period="2026-11-23",
                    target_period="2026-11-30",
                    scope={"factory_code": "F01", "line_code": "L01"},
                    force_drill=True,
                    timezone="Asia/Shanghai",
                ),
            )
            keyless_results[order] = sorted(
                (e.get("event_type"), e.get("anom_event_rows"), e.get("trace_degraded"))
                for e in (rep.get("conclusions") or {}).get("evidenced_associations") or []
                if e.get("kind") == "enriched_event"
            )
    assert keyless_results["tie_nokey_first"] == [("ROUTINE_CALIBRATION", 1000, True), ("TYPE_GOOD", 1, True)]
    assert keyless_results["tie_nokey_last"] == keyless_results["tie_nokey_first"]


@pytest.mark.asyncio
async def test_evidence_completeness_03_normal_dense_and_dense_distinct_ts_history(tmp_path: Path):
    """Covers `normal` (7/7 prior days), `dense` (7/7 + 1,000 same-ts noise on Nov 22),
    and `dense_distinct` (7/7 + 1,050 distinct-second noise rows on Nov 22).
    ALL three MUST prune TYPE_GOOD as routine (7/7 = 100%) with ZERO false positive!
    """
    base_hist = [
        (f"H-{day:02d}", f"2026-11-{day:02d} 10:00:00", "F01", "L01", "TYPE_GOOD", 10.0, "past")
        for day in range(16, 23)
    ]
    t0 = datetime(2026, 11, 22, 11, 0, 0)
    scenarios = {
        "normal": [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")] + base_hist,
        "dense": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")]
            + base_hist
            + [(f"N-{i:04d}", "2026-11-22 11:00:00", "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise") for i in range(1000)]
        ),
        "dense_distinct": (
            [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")]
            + base_hist
            + [
                (f"D-{i:04d}", (t0 + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"), "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise")
                for i in range(1050)
            ]
        ),
    }
    for cname, rows in scenarios.items():
        sub = tmp_path / cname
        async with isolated_sqlite_app_db(sub) as session:
            _, _, sealed, manual, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub, name=cname, rows=rows
            )
            assert _ev_tuples(sealed) == [], f"{cname}: false positive burst {_ev_tuples(sealed)}"
            assert _ev_tuples(manual) == [], f"{cname}: manual false positive {_ev_tuples(manual)}"
            l3 = sealed["attribution_tree"]["stages"]["l3_topology_events"]
            pruned = l3.get("pruned_background_events") or []
            assert any(p.get("event_type") == "TYPE_GOOD" and "100.0%" in str(p.get("reason") or "") for p in pruned), (
                f"{cname}: expected TYPE_GOOD pruned with 100.0% history rate, got {pruned}"
            )


@pytest.mark.asyncio
async def test_evidence_completeness_04_distinct_1000_vs_1001_and_sql_limit_before_executor(tmp_path: Path):
    """Verify exact 1,000 vs 1,001 DISTINCT timestamps AND SQL probe limit triggering
    before executor's 1,000-row cap (never relying on a hardcoded 2,000 threshold).
    """
    dec1_start = datetime(2026, 12, 1, 0, 0, 0)
    for cname, n_noise in (("distinct_1000", 999), ("distinct_1001", 1000)):
        sub = tmp_path / cname
        async with isolated_sqlite_app_db(sub) as session:
            rows = [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "probe GOOD")] + [
                (f"U-{i:04d}", (dec1_start + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"), "F01", "L01", "ROUTINE_CALIBRATION", 1.0, "noise")
                for i in range(n_noise)
            ]
            _, _, sealed, manual, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub, name=cname, rows=rows
            )
            expected = [("TYPE_GOOD", "GOOD", "2026-11-30", "v1", 1)]
            assert _ev_tuples(sealed) == expected, f"{cname}: failed {_ev_tuples(sealed)}"
            assert _ev_tuples(manual) == expected
            l3 = sealed["attribution_tree"]["stages"]["l3_topology_events"]
            comp = l3.get("event_evidence_completeness") or []
            assert comp and all(c.get("complete") is True for c in comp), f"{cname}: expected verified complete {comp}"


@pytest.mark.asyncio
async def test_evidence_completeness_05_budget_exhausted_current_and_history_negative_cases(tmp_path: Path):
    """True budget-exhausted negative cases (current window AND self-history) + full surface consistency:
    - Preserves main metric, factors, and already-seen raw records;
    - NEVER claims '未命中' / '没有匹配记录', complete counts, low historical rate, or significant enrichment;
    - Explains which stage is incomplete and how to fix & retry;
    - Consistent across sealed report, summary_markdown, weekly report, follow-up Q&A, and runtime-snapshot (anonymous + RBAC).
    """
    from agentlab_harness.config import AttributionConfig

    # --- Negative Case A: Current window truly exhausts bounded page budget ---
    sub_cur = tmp_path / "budget_cur"
    async with isolated_sqlite_app_db(sub_cur) as session:
        t0 = datetime(2026, 11, 30, 8, 0, 0)
        # 250 distinct timestamps on target day; tight page_size=25, max_pages=2 => max 50 groups < 250!
        rows_cur = [
            ("EARLY_HIT", "2026-11-30 07:00:00", "F01", "L01", "TYPE_EARLY", 25.0, "early visible record"),
        ] + [
            (
                f"C-{i:04d}",
                (t0 + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"),
                "F01",
                "L01",
                "TYPE_FLOOD",
                1.0,
                f"flood {i}",
            )
            for i in range(250)
        ] + [
            ("LATE_UNSEEN", "2026-11-30 23:30:00", "F01", "L01", "TYPE_LATE", 40.0, "late unseen record"),
        ]
        orig_init = AttributionConfig.__init__

        def _tight_cfg(self, **kwargs):
            kwargs.setdefault("event_page_size", 25)
            kwargs.setdefault("event_max_pages", 2)
            orig_init(self, **kwargs)

        with patch.object(AttributionConfig, "__init__", _tight_cfg):
            run_id, _, sealed, manual, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub_cur, name="budget_cur", rows=rows_cur
            )

        # 1. Main metric stays independently preserved (-10.0 pp)
        assert abs(float(sealed["delta"]) - (-10.0)) < 0.05
        assert sealed["conclusions"]["verified_facts"]

        # 2. Completeness explicitly records current_window incomplete
        l3 = sealed["attribution_tree"]["stages"]["l3_topology_events"]
        comp = l3.get("event_evidence_completeness") or []
        assert any(c.get("stage") == "current_window" and c.get("complete") is False for c in comp), comp

        # 3. NEVER assert significant association OR "未命中" / "没有匹配记录"
        assert _ev_tuples(sealed) == []
        assert _ev_tuples(manual) == []
        pending = sealed["conclusions"]["pending_verification"]
        assert not any(p.get("code") == "no_confirmed_event_explanation" for p in pending), pending
        assert any(p.get("code") == "current_event_evidence_incomplete" for p in pending), pending
        md = str(sealed.get("summary_markdown") or "")
        assert "没有匹配记录" not in md and "未命中已确认的关联事件" not in md
        assert any(w in md for w in ("未读全", "取证不完整", "上限", "预算"))

        # 4. Already-seen raw records MUST be preserved as partial observations
        partial = l3.get("partial_observed_events") or []
        assert partial, "Must preserve already-seen raw records before truncation!"
        assert any(
            p.get("event_type") == "TYPE_EARLY"
            and p.get("coverage_status") == "current_window_incomplete"
            and any(sr.get("source_record_id") == "EARLY_HIT" for sr in (p.get("sample_rows") or []))
            for p in partial
        ), partial
        assert sealed["fact_card"].get("partial_observed_events")

        # 5. Weekly report & Follow-up Q&A stay consistent
        async with SessionLocal() as reader:
            weekly = await build_weekly_report(reader, days=30)
            assert weekly["core_anomalies"]
            assert weekly["core_anomalies"][0].get("incomplete_event_evidence_count", 0) >= 1
            assert any(w in weekly["markdown"] for w in ("取证不完整", "未读全"))

            fu = await answer_diagnosis_followup(
                reader, report=sealed, question="今天有哪些关联事件？为什么没有列出完整事件？"
            )
            fu_text = str(fu.get("answer_markdown") or "") + str(fu.get("frozen_points") or "")
            assert any(w in fu_text for w in ("未读全", "取证不完整", "预算"))
            assert "没有匹配记录" not in fu_text

            # 6. Runtime snapshot: anonymous count only, zero raw identifiers, RBAC 403 for non-admin
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test") as client:
                with patch.object(
                    deps, "current_principal", lambda: deps.Principal(username="biz", role="user", verified=True, mode="local")
                ):
                    assert (await client.get("/api/monitoring/runtime-snapshot")).status_code == 403
                with patch.object(
                    deps, "current_principal", lambda: deps.Principal(username="admin", role="admin", verified=True, mode="local")
                ):
                    snap_res = await client.get("/api/monitoring/runtime-snapshot", params={"days": 7})
                    assert snap_res.status_code == 200
                    snap = snap_res.json()
                    assert snap["format"] == "agentlab.monitoring.v1"
                    assert snap["recent_reports"]
                    assert snap["recent_reports"][0].get("incomplete_event_evidence_count", 0) >= 1
                    for forbidden in ("EARLY_HIT", "TYPE_EARLY", "TYPE_FLOOD", "equip_events", "SELECT ", run_id):
                        assert forbidden not in snap_res.text

    # --- Negative Case B: History baseline truly exhausts budget (current window is complete!) ---
    sub_hist = tmp_path / "budget_hist"
    async with isolated_sqlite_app_db(sub_hist) as session:
        t_hist = datetime(2026, 11, 20, 8, 0, 0)
        rows_hist = [("GOOD", "2026-11-30 09:00:00", "F01", "L01", "TYPE_GOOD", 35.0, "target GOOD")] + [
            (
                f"H-{i:04d}",
                (t_hist + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"),
                "F01",
                "L01",
                "ROUTINE_NOISE",
                1.0,
                f"hist {i}",
            )
            for i in range(250)
        ] + [
            # Real routine occurrences of TYPE_GOOD sitting beyond page budget!
            (f"HG-{d:02d}", f"2026-11-{d:02d} 10:00:00", "F01", "L01", "TYPE_GOOD", 10.0, "past routine")
            for d in range(16, 20)
        ]

        orig_init = AttributionConfig.__init__

        def _tight_cfg_h(self, **kwargs):
            kwargs.setdefault("event_page_size", 25)
            kwargs.setdefault("event_max_pages", 2)
            orig_init(self, **kwargs)

        with patch.object(AttributionConfig, "__init__", _tight_cfg_h):
            _, _, sealed_h, manual_h, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub_hist, name="budget_hist", rows=rows_hist
            )

        l3_h = sealed_h["attribution_tree"]["stages"]["l3_topology_events"]
        comp_h = l3_h.get("event_evidence_completeness") or []
        assert any(c.get("stage") == "current_window" and c.get("complete") is True for c in comp_h), comp_h
        assert any(c.get("stage") == "self_history" and c.get("complete") is False for c in comp_h), comp_h
        # MUST NOT falsely claim TYPE_GOOD is a rare burst!
        assert _ev_tuples(sealed_h) == []
        assert _ev_tuples(manual_h) == []
        # MUST preserve current-day GOOD as partial observed record!
        partial_h = l3_h.get("partial_observed_events") or []
        assert any(
            p.get("event_type") == "TYPE_GOOD"
            and p.get("coverage_status") == "history_baseline_incomplete"
            and any(sr.get("source_record_id") == "GOOD" for sr in (p.get("sample_rows") or []))
            for p in partial_h
        ), partial_h
        pending_h = sealed_h["conclusions"]["pending_verification"]
        assert any(p.get("code") == "history_event_evidence_incomplete" for p in pending_h), pending_h
        assert not any(p.get("code") == "no_confirmed_event_explanation" for p in pending_h), pending_h
        assert "历史发生率 0.0%" not in str(sealed_h.get("summary_markdown") or "")

    # --- Negative Case C: Low executor max_rows (< SQL probe limit) caught via q_snap["truncated"] ---
    sub_exec = tmp_path / "exec_cap"
    async with isolated_sqlite_app_db(sub_exec) as session:
        t0 = datetime(2026, 11, 30, 8, 0, 0)
        rows_exec = [
            (f"E-{i:04d}", (t0 + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S"), "F01", "L01", "TYPE_EXEC", 1.0, "exec")
            for i in range(60)
        ]
        # Force executor cap to 20 rows (well below default 500/1000) and max_pages=2 => 40 < 60 => MUST catch truncated!
        from app.data import engine as data_engine

        orig_run_query = data_engine.run_query

        async def _capped_run_query(source, sql, *, limits=None, principal=None):
            if "equip_events" in str(sql):
                limits = QueryLimits(max_rows=20, max_bytes=1_000_000, timeout_seconds=30)
            return await orig_run_query(source, sql, limits=limits, principal=principal)

        def _tight_pages(self, **kwargs):
            kwargs.setdefault("event_page_size", 500)
            kwargs.setdefault("event_max_pages", 2)
            orig_init(self, **kwargs)

        with (
            patch.object(data_engine, "run_query", _capped_run_query),
            patch.object(AttributionConfig, "__init__", _tight_pages),
        ):
            _, _, sealed_e, _, _ = await _run_scheduled_and_manual(
                session, tmp_sub=sub_exec, name="exec_cap", rows=rows_exec
            )
        l3_e = sealed_e["attribution_tree"]["stages"]["l3_topology_events"]
        comp_e = l3_e.get("event_evidence_completeness") or []
        assert any(
            c.get("stage") == "current_window"
            and c.get("complete") is False
            and c.get("truncated_by") == "executor_limit"
            for c in comp_e
        ), comp_e
        assert _ev_tuples(sealed_e) == []
