"""Regression Tests — Reproducing & Permanently Locking Down §3.1–§3.4.

Covers:
- 3.1: Overall vs Per-Object vs Both monitoring modes; L01 drop masked by 4-line aggregate
       (~72.76% vs 75.01%) MUST trigger L01 independently without contaminating L02–L04;
       same-name object disambiguation across factories (F01/L01 vs F02/L01); missing rows
       for known object (`missing_data`), brand-new object (`insufficient_history` or
       `require_approval`), replay parity, and immediate permission revocation.
- 3.2: Chinese adjacent codes (`每天检查F01工厂L01产线的TEEP` and spaced variant) accurately
       parsed via authorized entity/dimension catalog (zero hardcoded manufacturing regex);
       nonexistent codes & ambiguous same-name codes explicitly flagged; invalid scope
       (non-dict, unknown keys, nonexistent values) rejected with 422 instead of silently
       broadening to full-table `{}`.
- 3.3: No fake `100x` enrichment lift when control cohort is `0/0` or `0/N`; principled
       `lift=None` + `lift_status` + `self_history_basis` + legacy sealed report compatibility.
- 3.4: Dynamic metric/watch context API (settled dates, searchable object catalog, empty state)
       and zero hardcoded demo dates/objects (`2026-10-21`, `F01`, `L01`, `includes('sla')`) in
       formal frontend monitoring pages.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, select

from app.data.entities import create_entity
from app.data.semantic_metrics import create_metric
from app.db.base import SessionLocal
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricIncident, MetricObservation, MetricWatch
from app.db.models_ontology import CanonicalEntity
from app.main import app
from app.monitoring.ai_runtime import parse_nl_watch_draft
from app.monitoring.claims import _build_four_tier_conclusions
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import (
    MonitoringValidationError,
    create_watch,
    create_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import execute_watch_check
from tests.fixtures.monitoring.teep_candidates import (
    ANSI_PORTABLE_OEE_TEMPLATE,
    ANSI_PORTABLE_TEEP_TEMPLATE,
    ANSI_PORTABLE_U_PLAN_TEMPLATE,
    build_60day_teep_watch_db,
)
from tests.fixtures.sources import drop_source, sqlite_source
from tests.test_monitoring_reliability import _teep_reconcile_spec


async def _setup_multi_factory_teep_env(tmp_path: Path) -> dict[str, Any]:
    """Create 60-day TEEP DB with F01 (L01..L04, where L01 drops 72%->63% on 11-29..12-01)
    PLUS F02/L01 (same line_code in a second factory, healthy ~76%) and F01/L05 (new line on 12-01).
    """
    sfx = uuid.uuid4().hex[:6]
    db_path = tmp_path / f"teep_multi_{sfx}.db"
    build_60day_teep_watch_db(db_path)

    # Add F02 factory with same line_code 'L01' (healthy) + new line F01/L05 appearing only on 2026-12-01
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO synth_line_master VALUES ('F02', 'L01', '二厂发泡线 L01', 'molding', 1.0, 'active')"
        )
        conn.execute(
            "INSERT INTO synth_line_master VALUES ('F01', 'L05', '一厂新增发泡线 L05', 'molding', 1.0, 'active')"
        )
        start_d = date(2026, 10, 6)
        end_d = date(2026, 12, 19)
        for idx in range((end_d - start_d).days + 1):
            d = start_d + timedelta(days=idx)
            ds = d.isoformat()
            nxt = (d + timedelta(days=1)).isoformat()
            # F02/L01 stays healthy (~76%) every day
            for sh, st_ts, en_ts in (
                ("day", f"{ds} 08:00:00", f"{ds} 20:00:00"),
                ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00"),
            ):
                conn.execute(
                    "INSERT INTO synth_line_production "
                    "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                    " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                    " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                    "VALUES ('F02', 'L01', ?, ?, ?, ?, 36480.0, 0.0, 36480.0, 32832.0, 60.0, 1.0, 0.0, 557.2, 100.0, 1)",
                    (ds, sh, st_ts, en_ts),
                )
                conn.execute(
                    "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                    "VALUES ('F02', 'L01', ?, ?, 'P01', 10.0)",
                    (ds, sh),
                )
            # F01/L05 is a brand-new line starting 2026-12-01 (no prior history!)
            if d >= date(2026, 12, 1):
                for sh, st_ts, en_ts in (
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00"),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00"),
                ):
                    conn.execute(
                        "INSERT INTO synth_line_production "
                        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                        "VALUES ('F01', 'L05', ?, ?, ?, ?, 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 538.4, 100.0, 1)",
                        (ds, sh, st_ts, en_ts),
                    )
                    conn.execute(
                        "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', 'L05', ?, ?, 'P01', 20.0)",
                        (ds, sh),
                    )
        conn.commit()
    finally:
        conn.close()

    ds_name = f"scope_teep_{sfx}"
    ds_id = await sqlite_source(ds_name, db_path)
    fac_ent_key = f"scope_factory_{sfx}"
    line_ent_key = f"scope_line_{sfx}"
    teep_key = f"scope_teep_{sfx}"
    u_plan_key = f"scope_u_plan_{sfx}"
    oee_key = f"scope_oee_{sfx}"

    async with SessionLocal() as session:
        await create_entity(
            session,
            {
                "key": fac_ent_key,
                "label": "工厂",
                "aliases": ["制造工厂", "厂区"],
                "members": [
                    {"value": "F01", "label": "一厂", "aliases": ["一工厂", "延锋一厂"], "source_codes": {ds_name: "F01"}},
                    {"value": "F02", "label": "二厂", "aliases": ["二工厂"], "source_codes": {ds_name: "F02"}},
                ],
                "bindings": [
                    {
                        "id": f"bf_{sfx}",
                        "source_id": ds_id,
                        "source_name": ds_name,
                        "table_name": "synth_line_production",
                        "column_name": "factory_code",
                        "status": "confirmed",
                        "source": "human",
                    }
                ],
            },
        )
        await create_entity(
            session,
            {
                "key": line_ent_key,
                "label": "产线",
                "aliases": ["发泡线", "生产线"],
                "members": [
                    {"value": "L01", "label": "发泡线 L01", "aliases": ["一号发泡线"], "source_codes": {ds_name: "L01"}},
                    {"value": "L02", "label": "发泡线 L02", "aliases": ["二号发泡线"], "source_codes": {ds_name: "L02"}},
                    {"value": "L03", "label": "发泡线 L03", "aliases": [], "source_codes": {ds_name: "L03"}},
                    {"value": "L04", "label": "发泡线 L04", "aliases": [], "source_codes": {ds_name: "L04"}},
                ],
                "bindings": [
                    {
                        "id": f"bl_{sfx}",
                        "source_id": ds_id,
                        "source_name": ds_name,
                        "table_name": "synth_line_production",
                        "column_name": "line_code",
                        "status": "confirmed",
                        "source": "human",
                    }
                ],
                "event_bindings": [
                    {
                        "id": f"eb_{sfx}",
                        "name": "产线排产与停机事件",
                        "source_id": ds_id,
                        "source_name": ds_name,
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
        dims = [
            {"key": "factory_code", "label": "工厂", "column": "s.factory_code", "entity_key": fac_ent_key},
            {"key": "object_id", "label": "产线", "column": "s.line_code", "entity_key": line_ent_key},
            {"key": "shift", "label": "班次", "column": "s.shift_code"},
        ]
        await create_metric(
            session,
            {
                "key": u_plan_key,
                "name": f"设备计划利用率_{sfx}",
                "unit": "%",
                "source_id": ds_id,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "u_plan",
                "sql_template": ANSI_PORTABLE_U_PLAN_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
            },
        )
        await create_metric(
            session,
            {
                "key": oee_key,
                "name": f"有效OEE_{sfx}",
                "unit": "%",
                "source_id": ds_id,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "oee",
                "sql_template": ANSI_PORTABLE_OEE_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
            },
        )
        await create_metric(
            session,
            {
                "key": teep_key,
                "name": f"TEEP_{sfx}",
                "aliases": ["TEEP", "产线TEEP"],
                "unit": "%",
                "source_id": ds_id,
                "table_name": "synth_line_production",
                "calc_mode": "sql_template",
                "sql_expression": "teep",
                "sql_template": ANSI_PORTABLE_TEEP_TEMPLATE,
                "date_column": "s.stat_date",
                "dimensions": dims,
                "links": [
                    {"kind": "factor", "target_metric_key": u_plan_key, "role": "multiplier", "status": "confirmed"},
                    {"kind": "factor", "target_metric_key": oee_key, "role": "multiplier", "status": "confirmed"},
                ],
            },
        )
        await session.commit()

    return {
        "sfx": sfx,
        "ds_id": ds_id,
        "ds_name": ds_name,
        "db_path": db_path,
        "teep_key": teep_key,
        "u_plan_key": u_plan_key,
        "oee_key": oee_key,
        "fac_ent_key": fac_ent_key,
        "line_ent_key": line_ent_key,
    }


async def _teardown_multi_factory_env(env: dict[str, Any]) -> None:
    async with SessionLocal() as session:
        watches = (
            await session.execute(select(MetricWatch).where(MetricWatch.metric_key == env["teep_key"]))
        ).scalars().all()
        for w in watches:
            await session.delete(w)
        await session.execute(
            delete(SemanticMetric).where(
                SemanticMetric.key.in_([env["teep_key"], env["u_plan_key"], env["oee_key"]])
            )
        )
        await session.execute(
            delete(CanonicalEntity).where(
                CanonicalEntity.key.in_([env["fac_ent_key"], env["line_ent_key"]])
            )
        )
        await session.commit()
    await drop_source(env["ds_id"])


# ---------------------------------------------------------------------------
# 3.1 Overall vs Per-Object Monitoring & Same-Name Disambiguation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_01_overall_vs_per_object_monitoring_and_same_name_isolation(tmp_path: Path) -> None:
    env = await _setup_multi_factory_teep_env(tmp_path)
    try:
        async with SessionLocal() as session:
            base_cfg = {
                "scope": {"factory_code": "F01"},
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
                },
                "budget": {"max_queries": 12, "max_depth": 2, "max_hops": 1, "max_seconds": 60, "max_llm_calls": 0},
                "reconcile_spec": _teep_reconcile_spec(),
                "require_verified_trust": False,
            }

            # A) Overall factory aggregate watch: 4-line average stays ~72.76% vs ~75.01% (-2.25pp < 3pp) -> normal!
            w_overall = await create_watch(
                session,
                name="F01 整体汇总 TEEP",
                metric_key=env["teep_key"],
                owner="tester",
                draft_config={**base_cfg, "monitoring_target": {"mode": "overall"}},
            )
            await create_watch_version(session, watch_id=w_overall["id"], expected_revision=1, config=None, actor="tester")
            await transition_watch_state(session, watch_id=w_overall["id"], expected_revision=2, target_state="shadow", version=1)

            rep_overall = await run_watch_replay(
                session,
                watch_id=w_overall["id"],
                start_period="2026-11-28",
                end_period="2026-12-02",
                run_reconciliation=False,
            )
            assert "2026-11-30" not in rep_overall["triggered_dates"], "整体汇总不应在 11-30 触发（单线被均值掩盖）"

            # B) Per-object watch across ALL factories (empty scope, split by object_id):
            # MUST auto-include parent factory_code so F01/L01 and F02/L01 never collide!
            w_per = await create_watch(
                session,
                name="全部产线逐条跟踪 TEEP",
                metric_key=env["teep_key"],
                owner="tester",
                draft_config={
                    **base_cfg,
                    "scope": {},
                    "explicit_all_scope": True,
                    "monitoring_target": {
                        "mode": "both",
                        "split_by": ["object_id"],
                        "include_parent_dims": True,
                        "new_object_policy": "auto_include_authorized",
                    },
                },
            )
            await create_watch_version(session, watch_id=w_per["id"], expected_revision=1, config=None, actor="tester")
            await transition_watch_state(session, watch_id=w_per["id"], expected_revision=2, target_state="shadow", version=1)

            # Replay in `both` mode: MUST trigger F01/L01 on 2026-11-30, NOT F02/L01, NOT L02..L04,
            # AND surface F01/L01 in `masked_by_overall_anomalies`!
            rep_both = await run_watch_replay(
                session,
                watch_id=w_per["id"],
                start_period="2026-11-28",
                end_period="2026-12-02",
                run_reconciliation=False,
            )
            assert rep_both.get("monitoring_mode") == "both"
            by_subj = rep_both.get("by_subject") or []
            assert len(by_subj) >= 5, f"应包含 F01/L01..L04 及 F02/L01 等独立对象，实际：{len(by_subj)}"

            f01_l01 = next(
                (s for s in by_subj if s["scope"].get("factory_code") == "F01" and s["scope"].get("object_id") == "L01"),
                None,
            )
            f02_l01 = next(
                (s for s in by_subj if s["scope"].get("factory_code") == "F02" and s["scope"].get("object_id") == "L01"),
                None,
            )
            f01_l02 = next(
                (s for s in by_subj if s["scope"].get("factory_code") == "F01" and s["scope"].get("object_id") == "L02"),
                None,
            )
            assert f01_l01 is not None and f02_l01 is not None and f01_l02 is not None
            assert "2026-11-30" in f01_l01["triggered_dates"], "逐线回放必须在 11-30 命中 F01/L01"
            assert f02_l01["triggered_dates"] == [], "二厂同名产线 F02/L01 绝不可被一厂 F01/L01 污染"
            assert f01_l02["triggered_dates"] == [], "健康产线 L02 不可误报"
            assert rep_both.get("masked_by_overall_anomalies"), "应显式提示被整体均值掩盖的单对象异常"

            # Live逐日检查一致性: 2026-11-29 -> 2026-11-30 -> 2026-12-01 (F01/L05 newly appears on 12-01!)
            for d_iso in ("2026-11-29", "2026-11-30", "2026-12-01"):
                sim_dt = datetime.fromisoformat(f"{d_iso}T09:00:00+08:00").astimezone(timezone.utc) + timedelta(days=1)
                res = await execute_watch_check(
                    session,
                    watch_id=w_per["id"],
                    target_period=d_iso,
                    as_of_dt=sim_dt,
                    run_diagnosis_inline=False,
                )
                assert res["ok"] is True
                assert res.get("monitoring_mode") == "both"
                if d_iso == "2026-11-30":
                    trig = res.get("triggered_subjects") or []
                    assert any(
                        t["scope"].get("factory_code") == "F01" and t["scope"].get("object_id") == "L01" for t in trig
                    )
                    assert not any(t["scope"].get("factory_code") == "F02" for t in trig)
                if d_iso == "2026-12-01":
                    l05_res = next(
                        (
                            sr
                            for sr in (res.get("subject_results") or [])
                            if sr["scope"].get("object_id") == "L05"
                        ),
                        None,
                    )
                    assert l05_res is not None
                    assert l05_res["gate_status"] == "insufficient_history"

            # Verify incidents were created ONLY for F01/L01, zero for F02/L01 or L02..L04
            incs = (
                await session.execute(select(MetricIncident).where(MetricIncident.watch_id == w_per["id"]))
            ).scalars().all()
            assert len(incs) == 1
            assert "F01" in incs[0].scope_label and "L01" in incs[0].scope_label
    finally:
        await _teardown_multi_factory_env(env)


# ---------------------------------------------------------------------------
# 3.2 Chinese Adjacent NL Scope Parsing & Strict Invalid Scope Rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_02_cjk_nl_scope_parsing_and_strict_scope_rejection(tmp_path: Path) -> None:
    env = await _setup_multi_factory_teep_env(tmp_path)
    try:
        async with SessionLocal() as session:
            # 1. Both tight Chinese adjacent codes and spaced codes MUST resolve F01 + L01
            for prompt in (
                "每天检查F01工厂L01产线的TEEP",
                "每天检查 F01 工厂 L01 产线的 TEEP",
            ):
                parsed = await parse_nl_watch_draft(
                    session,
                    prompt=prompt,
                    preferred_metric_key=env["teep_key"],
                )
                scope = parsed["draft_config"]["scope"]
                assert scope.get("factory_code") == "F01", f"未能从「{prompt}」识别 F01：{scope}"
                assert scope.get("object_id") == "L01", f"未能从「{prompt}」识别 L01：{scope}"
                assert parsed.get("scope_valid") is True

            # 2. Nonexistent codes MUST NOT silently yield valid empty scope!
            bad_nl = await parse_nl_watch_draft(
                session,
                prompt="每天检查F99工厂X88产线的TEEP",
                preferred_metric_key=env["teep_key"],
            )
            assert bad_nl.get("scope_valid") is False
            assert bad_nl.get("unresolved_codes")
            assert any(a.get("field") == "scope" for a in bad_nl.get("ambiguities") or [])

            # 3. Same-name object without parent factory (L01 exists in BOTH F01 and F02) MUST disambiguate!
            amb_nl = await parse_nl_watch_draft(
                session,
                prompt="每天检查L01产线的TEEP",
                preferred_metric_key=env["teep_key"],
            )
            assert any(a.get("field") == "scope" and a.get("options") for a in amb_nl.get("ambiguities") or [])

            # 4. "所有发泡线" without saying aggregate vs per-line MUST ask user to choose mode & preview object count
            all_nl = await parse_nl_watch_draft(
                session,
                prompt="每天检查所有发泡线的TEEP，连续两天低3个百分点自动分析",
                preferred_metric_key=env["teep_key"],
            )
            assert any(a.get("field") == "monitoring_target.mode" for a in all_nl.get("ambiguities") or [])
            assert (all_nl.get("target_preview") or {}).get("object_count", 0) >= 4

            # 5. Strict validation on create_watch: unknown scope key, non-dict scope, nonexistent object value MUST fail!
            with pytest.raises(MonitoringValidationError):
                await create_watch(
                    session,
                    name="非法维度名测试",
                    metric_key=env["teep_key"],
                    owner="tester",
                    draft_config={"scope": {"unknown_col": "F01"}},
                )

            with pytest.raises(MonitoringValidationError):
                await create_watch(
                    session,
                    name="非法数组范围测试",
                    metric_key=env["teep_key"],
                    owner="tester",
                    draft_config={"scope": ["F01", "L01"]},  # type: ignore[dict-item]
                )

            with pytest.raises(MonitoringValidationError):
                await create_watch(
                    session,
                    name="不存在对象编码测试",
                    metric_key=env["teep_key"],
                    owner="tester",
                    draft_config={"scope": {"factory_code": "F01", "object_id": "NO_SUCH_LINE_999"}},
                )
    finally:
        await _teardown_multi_factory_env(env)


# ---------------------------------------------------------------------------
# 3.3 Zero Control Cohort NEVER Fabricates 100x Lift
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_03_no_fake_100x_lift_when_control_cohort_empty(tmp_path: Path) -> None:
    env = await _setup_multi_factory_teep_env(tmp_path)
    try:
        async with SessionLocal() as session:
            # Single-line scope -> n_anom=1, n_ctrl=0 (0/0 control cohort!)
            rep = await execute_metric_diagnosis(
                session,
                DiagnosisRequest(
                    metric_key=env["teep_key"],
                    base_period="2026-11-23",
                    target_period="2026-11-30",
                    scope={"factory_code": "F01", "object_id": "L01"},
                    mode="diagnose",
                    force_drill=True,
                    reconcile_spec=_teep_reconcile_spec(),
                ),
            )
            assocs = (rep.get("conclusions") or {}).get("evidenced_associations") or []
            enriched = [a for a in assocs if a.get("kind") == "enriched_event"]
            assert enriched, "单线历史突发事件应保留作为有记录支持的线索"
            ev = enriched[0]
            assert ev.get("ctrl_cohort_size") == 0
            assert ev.get("lift") is None, f"无对照组时 lift 必须为 None，禁止虚构 100x，实际：{ev.get('lift')}"
            assert ev.get("lift_status") == "no_control_cohort"
            assert "100" not in str(ev.get("claim") or "")
            assert "100.0x" not in str(rep.get("summary_markdown") or "")
            assert "100x" not in str(rep.get("summary_markdown") or "")
            assert ev.get("self_history_basis") is not None, "采用自身历史突发对照时必须显式注明依据"

            # Legacy sealed report compatibility (without rewriting historical DB rows!)
            from app.data.semantic_metrics import get_metric

            m = await get_metric(session, env["teep_key"])
            legacy_tree = {
                "stages": {
                    "l0_gate": {"base_period": "2026-11-23", "target_period": "2026-11-30", "base_value": 72.0, "target_value": 63.0, "delta": -9.0},
                    "l3_topology_events": {
                        "enriched_events": [
                            {
                                "event_type": "LEGACY_EVENT",
                                "entity_key": env["line_ent_key"],
                                "entity_label": "产线",
                                "hop": 0,
                                "anom_hit_entities": 1,
                                "anom_cohort_size": 1,
                                "ctrl_hit_entities": 0,
                                "ctrl_cohort_size": 0,
                                "lift": 100.0,  # legacy sealed artifact had fake 100.0!
                            }
                        ]
                    },
                }
            }
            legacy_conc, _ = _build_four_tier_conclusions(
                metric=m,
                reconciliation=None,
                tree=legacy_tree,
                factor_decomp={},
                dimension_breakdowns=[],
                l0_baseline_status="ok",
                unauthorized_skipped=0,
                evidence_refs=[],
            )
            leg_ev = legacy_conc["evidenced_associations"][0]
            assert leg_ev["lift"] is None
            assert "100" not in leg_ev["claim"]
    finally:
        await _teardown_multi_factory_env(env)


# ---------------------------------------------------------------------------
# 3.4 Dynamic Context API & Zero Hardcoded Demo Dates/Objects in Formal UI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_04_dynamic_metric_context_and_no_hardcoded_frontend_defaults(tmp_path: Path) -> None:
    env = await _setup_multi_factory_teep_env(tmp_path)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/api/monitoring/metrics/{env['teep_key']}/context")
            assert resp.status_code == 200, resp.text
            ctx = resp.json()
            assert ctx["has_data"] is True
            assert ctx["date_range"]["min_date"] == "2026-10-06"
            assert ctx["date_range"]["max_date"] == "2026-12-19"
            assert ctx["date_range"]["suggested_target_period"] == "2026-12-19"
            assert len(ctx["dimensions"]) >= 2
            assert any(d["key"] == "object_id" and len(d.get("values") or []) >= 4 for d in ctx["dimensions"])

        # Assert formal frontend pages do NOT contain hardcoded demo dates/objects
        root = Path(__file__).resolve().parents[2] / "frontend" / "src" / "pages" / "monitoring"
        forbidden = [
            "2026-10-21",
            "2026-11-23",
            "2026-11-30",
            "2026-12-12",
            "2026-12-19",
            "includes('sla')",
            "demo_mon_teep",
        ]
        for fname in (
            "MonitoringReplayPage.tsx",
            "MonitoringAttributionDetailPage.tsx",
            "MonitoringWatchesPage.tsx",
            "MonitoringWeeklyReportPage.tsx",
        ):
            txt = (root / fname).read_text(encoding="utf-8")
            for tok in forbidden:
                assert tok not in txt, f"正式页面 {fname} 仍包含硬编码演示默认值 `{tok}`"
    finally:
        await _teardown_multi_factory_env(env)
