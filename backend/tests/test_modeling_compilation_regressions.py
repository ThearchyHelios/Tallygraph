"""Permanent Regression Suite Locking Down Audit Cases J–P & Deep Dual-Industry Attribution.

Written RED-FIRST before fixes to prove every single defect in reconciliation & compilation regressions is reproduced
with exact business assertions, and kept permanently after fixing:
- (Cases J & P): Partial verification cannot clear full-matrix failures; unmapped rules block verification & publish.
- (Cases K & M split-row): v2 rule acceptance recompiles executable SQL (72.22% -> 58.33%) & invalidates old verify;
  legitimate split-shift work orders reconcile cleanly at 72.22% while conflicting capacity / duplicate ingestion still block.
- (Cases M & N): Published factor links require verified executable child metrics; real event_type column detection
  (never factory_code/region_code); full L01 & WH01 grounded attribution (exact shift/carrier contributions, published factors,
  verbatim event evidence, causal control when event removed).
- (Case L): Interruption after watch version creation & before activation resumes existing v2 cleanly without duplicate v3.
- P1 (Case O): Arbitrary renamed customer columns (`biz_day`, `accepted_qty`, `max_by_team`, plus an unseen second rename set
  & AI-validated concept mapping + explicit user mapping save) compile, verify, publish, monitor & attribute cleanly;
  genuinely unmappable tables emit an actionable mapping prompt instead of 0 metrics + 4 orphan questions.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricIncident, MetricObservation, MetricWatch, MetricWatchVersion
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from app.modeling.analyzer import (
    add_source_document,
    create_workspace,
    get_workspace_detail,
    run_workspace_analysis,
)
from app.modeling.maintenance import (
    apply_v2_diff_decisions,
    import_revised_spec_and_diff,
)
from app.modeling.publisher import (
    create_watch_draft_from_modeling,
    preview_publish_impact,
    publish_workspace_candidates,
    rollback_publish_snapshot,
)
from app.modeling.questions import resolve_modeling_question
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import (
    MonitoringValidationError,
    create_watch,
    create_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import execute_watch_check
from app.data.semantic_metrics import create_metric, get_metric
from tests.appdb import isolated_sqlite_app_db
from tests.test_modeling_e2e import _create_reconciliation_sqlite
from tests.test_modeling_blank_e2e import (
    _build_blank_logistics_70d_db,
    _build_blank_mfg_60d_db,
    _make_docx_bytes,
    _make_xlsx_bytes,
)
from tests.test_modeling_reconciliation_regressions import _register_with_schema


@pytest.fixture
async def db_session(tmp_path: Path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


# ---------------------------------------------------------------------------
# Cases J & P: Persistent Full Verification Matrix & Unmapped Rule Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0a_case_j_partial_reverify_cannot_bypass_full_failure(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE line_shift_prod SET good_racks = 500 WHERE object_id = 'L02'")
    ds = await _register_with_schema(db_session, name="p0a_j_ds", db_path=db_path)

    correct_sql = (
        "SELECT stat_date AS period, ROUND(SUM(good_racks)*100.0/NULLIF(SUM(theory_racks_shift),0),2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": correct_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )
    ws = await create_workspace(db_session, name="Case J 局部核验", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="双线独立参考",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
            "rows": [
                {"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22},
                {"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L02", "expected_value": 72.22},
            ],
        }],
        actor="tester",
    )
    await run_workspace_analysis(db_session, ws["id"], actor="tester")
    det0 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    m0 = next(c for c in det0["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m0["verification_status"] == "failed"
    assert m0["verification_report"]["coverage"]["required_count"] == 2
    assert m0["verification_report"]["coverage"]["verified_count"] == 1
    assert m0["verification_report"]["coverage"]["failed_count"] == 1

    # Partial re-verification of ONLY passing L01 MUST NOT clear L02's failure!
    await verify_workspace_candidates(db_session, ws["id"], scope={"factory_code": "F01", "object_id": "L01"})
    det1 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    m1 = next(c for c in det1["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m1["verification_status"] == "failed"
    assert m1["verification_report"]["coverage"]["required_count"] == 2
    assert m1["verification_report"]["coverage"]["verified_count"] == 1
    assert m1["verification_report"]["coverage"]["failed_count"] == 1

    prev1 = await preview_publish_impact(db_session, workspace_id=ws["id"], selected_candidate_keys=["legacy_teep"])
    assert prev1["can_publish"] is False
    with pytest.raises(MonitoringValidationError):
        await publish_workspace_candidates(
            db_session,
            workspace_id=ws["id"],
            selected_candidate_keys=["legacy_teep"],
            expected_revision=det1["revision"],
            request_id="j_must_block",
            actor="builder",
        )
    with pytest.raises(MonitoringValidationError):
        await create_watch_draft_from_modeling(
            db_session,
            workspace_id=ws["id"],
            candidate_key="legacy_teep",
            name="blocked_watch",
            scope={},
            explicit_all_scope=True,
            actor="tester",
        )

    # Now fix L02 data -> re-verify L02 -> full matrix reaches 2/2 -> publish succeeds!
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE line_shift_prod SET good_racks = 650 WHERE object_id = 'L02'")
    await verify_workspace_candidates(db_session, ws["id"], scope={"factory_code": "F01", "object_id": "L02"})
    det2 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    m2 = next(c for c in det2["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m2["verification_status"] == "verified"
    assert m2["verification_report"]["coverage"]["required_count"] == 2
    assert m2["verification_report"]["coverage"]["verified_count"] == 2
    pub_ok = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=["legacy_teep"],
        expected_revision=det2["revision"],
        request_id="j_now_ok",
        actor="builder",
    )
    assert pub_ok["ok"] is True


@pytest.mark.asyncio
async def test_p0a_case_p_unmapped_factory_calendar_blocks_verify_and_publish(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = tmp_path / "p_cal.db"
    _build_blank_mfg_60d_db(db_path)
    ds = await _register_with_schema(db_session, name="p0a_p_ds", db_path=db_path)
    ws = await create_workspace(db_session, name="Case P 工厂日历未映射", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="规范v1",
        raw_text="制造部 TEEP：分子 good_racks 扣减按生产发生日 prod_date 归属的 scrap_racks，分母 theory_racks_shift，夜班归属可按工厂生产日历。",
        actor="tester",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="参考日报",
        doc_role="reference_answer",
        raw_bytes=_make_xlsx_bytes(
            "独立核算",
            ["period", "factory_code", "line_code", "expected_value"],
            [["2026-11-23", "F01", "L01", 72.22], ["2026-11-30", "F01", "L01", 62.22]],
        ),
        filename="ref.xlsx",
        actor="tester",
    )
    det = await run_workspace_analysis(db_session, ws["id"], actor="tester")
    for q in det["questions"]:
        opt = "factory_calendar" if q["question_key"] == "cross_day_shift_attribution" else q["recommended_option"]
        await resolve_modeling_question(
            db_session, workspace_id=ws["id"], question_id=q["id"],
            action="answer", expected_revision=q["revision"], actor="biz",
            selected_option=opt, reason="按工厂日历",
        )
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_p = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    pm = next(c for c in det_p["candidates"] if c["kind"] == "metric")
    assert pm["payload"].get("unmapped_rules")
    # Unmapped critical rule MUST block verified status & publish!
    assert pm["verification_status"] != "verified"
    assert pm["blocks_formal_alert"] is True
    prev = await preview_publish_impact(db_session, workspace_id=ws["id"], selected_candidate_keys=[pm["candidate_key"]])
    assert prev["can_publish"] is False
    assert any(b["code"] == "unmapped_business_rule" for b in prev["blockers"])
    with pytest.raises(MonitoringValidationError):
        await publish_workspace_candidates(
            db_session,
            workspace_id=ws["id"],
            selected_candidate_keys=[pm["candidate_key"]],
            expected_revision=det_p["revision"],
            request_id="p_must_block",
            actor="builder",
        )

    # Switching back to executable rule (`shift_start_date`) clears unmapped_rules -> verifies & publishes!
    q_cd = next(q for q in det_p["questions"] if q["question_key"] == "cross_day_shift_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws["id"], question_id=q_cd["id"],
        action="withdraw", expected_revision=q_cd["revision"], actor="biz", reason="改选可执行规则",
    )
    det_p2 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    q_cd2 = next(q for q in det_p2["questions"] if q["question_key"] == "cross_day_shift_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws["id"], question_id=q_cd2["id"],
        action="answer", expected_revision=q_cd2["revision"], actor="biz",
        selected_option="shift_start_date", reason="改按开班日",
    )
    det_p3 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    pm3 = next(c for c in det_p3["candidates"] if c["candidate_key"] == pm["candidate_key"])
    assert not pm3["payload"].get("unmapped_rules")
    assert pm3["verification_status"] == "verified"


# ---------------------------------------------------------------------------
# Case K: v2 Diff Rule Acceptance Must Recompile SQL & Re-Verify
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0b_case_k_v2_diff_acceptance_recompiles_sql_and_invalidates_old_verify(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE scrap_log SET prod_date='2026-11-24', scrap_date='2026-11-23'")
    ds = await _register_with_schema(db_session, name="p0b_k_ds", db_path=db_path)

    bad_sql = (
        "SELECT stat_date AS period, ROUND((SUM(good_racks) - (SELECT COALESCE(SUM(scrap_racks), 0) FROM scrap_log)) "
        "* 100.0 / NULLIF(SUM(full_day_theory_racks), 0), 2) AS value FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": bad_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )
    ws = await create_workspace(db_session, name="Case K V2规则重编译", domain_label="制造", source_ids=[ds.id], owner="tester")
    for title, txt in [
        ("新规范", "TEEP 为良品架数 good_racks 扣除生产发生日 prod_date 报废，除以各班理论产能 theory_racks_shift。夜班归入开班日。全天产能按班次预聚合。"),
        ("原规范", "报废按登记日；夜班归入结束日；每行按全天直接求和。"),
    ]:
        await add_source_document(db_session, workspace_id=ws["id"], title=title, raw_text=txt, actor="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="V1独立参考",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
            "rows": [{"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22}],
        }],
        actor="tester",
    )
    det = await run_workspace_analysis(db_session, ws["id"], actor="tester")
    for q in det["questions"]:
        await resolve_modeling_question(
            db_session, workspace_id=ws["id"], question_id=q["id"],
            action="answer", expected_revision=q["revision"], actor="biz",
            selected_option=q["recommended_option"], reason="V1确认",
        )
    det_v1 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    m_v1 = next(c for c in det_v1["candidates"] if c["candidate_key"] == "legacy_teep")
    sql_v1 = m_v1["payload"]["technical"]["sql_template"]
    assert m_v1["verification_status"] == "verified"
    assert m_v1["verification_report"]["comparisons"][0]["candidate_value"] == pytest.approx(72.22, abs=0.05)

    pub1 = await publish_workspace_candidates(
        db_session, workspace_id=ws["id"], selected_candidate_keys=["legacy_teep"],
        expected_revision=det_v1["revision"], request_id="k_pub_v1", actor="builder",
    )
    assert pub1["ok"] is True

    # Import v2 spec switching scrap to registration_date & accept the diff!
    await import_revised_spec_and_diff(
        db_session, workspace_id=ws["id"], candidate_key="legacy_teep",
        title="V2报废修订", raw_text="修订说明：报废按登记日统一扣减。", actor="biz",
    )
    await apply_v2_diff_decisions(
        db_session, workspace_id=ws["id"], candidate_key="legacy_teep",
        accept_fields=["deduction_date_rule"], reject_fields=[], actor="biz",
    )
    det_v2 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    m_v2 = next(c for c in det_v2["candidates"] if c["candidate_key"] == "legacy_teep")
    sql_v2 = m_v2["payload"]["technical"]["sql_template"]

    # Case K assertions: SQL MUST change to d.scrap_date, value MUST change to 58.33%, old 72.22% ref MUST FAIL!
    assert sql_v2 != sql_v1
    assert "d.scrap_date" in sql_v2
    assert m_v2["verification_status"] == "failed"
    assert m_v2["verification_report"]["comparisons"][0]["candidate_value"] == pytest.approx(58.33, abs=0.05)
    prev_fail = await preview_publish_impact(db_session, workspace_id=ws["id"], selected_candidate_keys=["legacy_teep"])
    assert prev_fail["can_publish"] is False


# ---------------------------------------------------------------------------
# Case L: Idempotent Watch Migration Across Mid-Activation Interruption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0d_case_l_migration_interruption_after_version_create_no_duplicate_v3(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    ds = await _register_with_schema(db_session, name="p0d_l_ds", db_path=db_path)

    bad_sql = (
        "SELECT stat_date AS period, ROUND((SUM(good_racks) - (SELECT COALESCE(SUM(scrap_racks), 0) FROM scrap_log)) "
        "* 100.0 / NULLIF(SUM(full_day_theory_racks), 0), 2) AS value FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    corrected_sql = (
        "SELECT stat_date AS period, ROUND(SUM(good_racks)*100.0/NULLIF(SUM(theory_racks_shift),0),2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": bad_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )
    ws = await create_workspace(db_session, name="Case L 中断恢复", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="参考",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
            "rows": [{"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22}],
        }],
        actor="tester",
    )
    await run_workspace_analysis(db_session, ws["id"], actor="tester")
    w_obj = await create_watch(db_session, name="旧版任务", owner="tester", metric_key="legacy_teep", draft_config={"scope": {}})
    w_id = w_obj["id"]
    await create_watch_version(db_session, watch_id=w_id, expected_revision=int(w_obj["revision"]), actor="tester", config=None)
    await transition_watch_state(db_session, watch_id=w_id, target_state="shadow", expected_revision=2)

    cand = (
        await db_session.execute(
            select(ModelingCandidate).where(ModelingCandidate.workspace_id == ws["id"], ModelingCandidate.kind == "metric")
        )
    ).scalar_one()
    cand.payload = {**cand.payload, "technical": {**cand.payload["technical"], "sql_template": corrected_sql}}
    cand.status = "confirmed"
    await db_session.commit()
    await verify_workspace_candidates(db_session, ws["id"])
    det = await get_workspace_detail(db_session, ws["id"], include_technical=True)

    params = dict(
        workspace_id=ws["id"],
        selected_candidate_keys=["legacy_teep"],
        expected_revision=det["revision"],
        request_id="case_l_req_1",
        actor="builder",
        watch_migration_mode="migrate_selected",
        selected_watch_ids=[w_id],
    )
    # Interrupt AFTER create_watch_version commits v2 and BEFORE transition_watch_state activates v2!
    with patch("app.monitoring.store.transition_watch_state", side_effect=RuntimeError("simulated_mid_activation_crash")):
        with pytest.raises(RuntimeError, match="simulated_mid_activation_crash"):
            await publish_workspace_candidates(db_session, **params)

    # Snapshot MUST be `migration_incomplete`
    snaps = (await db_session.execute(select(ModelingPublishSnapshot))).scalars().all()
    assert len(snaps) == 1 and snaps[0].status == "migration_incomplete"

    # Retry with SAME request_id -> MUST reuse existing v2 and activate it (ZERO duplicate v3!!)!
    res_retry = await publish_workspace_candidates(db_session, **params)
    assert res_retry["ok"] is True
    w_after = await db_session.get(MetricWatch, w_id)
    vers = (
        await db_session.execute(
            select(MetricWatchVersion).where(MetricWatchVersion.watch_id == w_id).order_by(MetricWatchVersion.version.asc())
        )
    ).scalars().all()
    assert w_after.active_version == 2
    assert [(v.version, v.metric_key) for v in vers] == [(1, "legacy_teep"), (2, "legacy_teep_v2")]

    # Second idempotent replay returns deduplicated without creating v3
    res_dup = await publish_workspace_candidates(db_session, **params)
    assert res_dup["ok"] is True and res_dup["idempotent_replay"] is True
    vers_after = (await db_session.execute(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == w_id))).scalars().all()
    assert len(vers_after) == 2

    # Rollback reverts watch back to v1's metric_key via a new immutable rollback version cleanly!
    det_rb = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    await rollback_publish_snapshot(
        db_session,
        workspace_id=ws["id"],
        target_snapshot_version=res_retry["snapshot_version"],
        expected_revision=det_rb["revision"],
        request_id="case_l_rb_1",
        actor="builder",
        reason="回退测试",
    )
    await db_session.refresh(w_after)
    assert w_after.metric_key == "legacy_teep"
    rb_ver_row = (
        await db_session.execute(
            select(MetricWatchVersion).where(
                MetricWatchVersion.watch_id == w_id,
                MetricWatchVersion.version == w_after.active_version,
            )
        )
    ).scalar_one()
    assert rb_ver_row.metric_key == "legacy_teep"
    assert rb_ver_row.rolled_back_from_version == 1


# ---------------------------------------------------------------------------
# Cases M & N: Split-Row Consistency, Executable Factors,
# Real Event Columns & Deep Dual-Industry Attribution (L01 & WH01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0bc_case_m_manufacturing_split_rows_factors_events_and_deep_l01_attribution(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = tmp_path / "case_m_mfg.db"
    _build_blank_mfg_60d_db(db_path)
    ds = await _register_with_schema(db_session, name="case_m_mfg_ds", db_path=db_path)

    ws = await create_workspace(db_session, name="Case M 制造完整归因", domain_label="离散制造", source_ids=[ds.id], owner="biz")
    docx_a = _make_docx_bytes([
        "制造部 TEEP：分子为良品模架 good_racks 扣除按生产发生日（prod_date）归属的报废模架 scrap_racks。",
        "分母为按班次理论满载模架 theory_racks_shift，同日多行拆单须按班次预聚合。夜班归入开班日。停机事件需现场核实。",
    ])
    docx_b = _make_docx_bytes(["旧规范：夜班跨零点归入结束日，报废按登记日，全天理论产能直接求和。"])
    xlsx_ref = _make_xlsx_bytes(
        "独立核算",
        ["period", "factory_code", "line_code", "expected_value"],
        [
            ["2026-11-18", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L02", 72.22],
            ["2026-11-30", "F01", "L01", 62.22],
            ["2026-11-30", "F01", "L02", 74.44],
        ],
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver") as client:
        for fn, blob, role in [
            ("spec1.docx", docx_a, "business_spec"),
            ("spec2.docx", docx_b, "business_spec"),
            ("ref.xlsx", xlsx_ref, "reference_answer"),
        ]:
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fn.endswith(".xlsx") else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            r = await client.post(
                f"/api/modeling/workspaces/{ws['id']}/documents/upload",
                data={"doc_role": role},
                files={"file": (fn, blob, mime)},
            )
            assert r.status_code == 201, r.text

    det = await run_workspace_analysis(db_session, ws["id"], actor="biz")
    for q in det["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session, workspace_id=ws["id"], question_id=q["id"],
                action="answer", expected_revision=q["revision"], actor="biz",
                selected_option=q["recommended_option"], reason="按制造新规范",
            )
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)

    # 1. Event binding MUST map event_type_column == 'event_type' (NEVER 'factory_code'!)
    ev_cand = next(c for c in det_v["candidates"] if c["kind"] == "event_binding")
    assert ev_cand["payload"]["technical"]["event_type_column"] == "event_type"

    # 2. Factor children MUST be verified (via independent numerator/denominator + closure) AND dangling publish MUST be blocked!
    metric_cands = [c for c in det_v["candidates"] if c["kind"] == "metric"]
    primary_key = metric_cands[0]["candidate_key"]
    factor_link_cand = next(c for c in det_v["candidates"] if c["kind"] == "factor_link")
    factor_child_keys = factor_link_cand["payload"]["factor_metric_keys"]
    assert len(factor_child_keys) == 2

    # Attempting to publish factor_link WITHOUT its child metrics MUST be blocked!
    bad_prev = await preview_publish_impact(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[primary_key, factor_link_cand["candidate_key"]],
    )
    assert bad_prev["can_publish"] is False
    assert any(b["code"] == "missing_factor_dependency" for b in bad_prev["blockers"])

    # Publishing primary + BOTH verified factor children + factor_link + entity + event_binding succeeds cleanly!
    for fk in factor_child_keys:
        fc = next(c for c in det_v["candidates"] if c["candidate_key"] == fk)
        assert fc["verification_status"] == "verified", f"Factor {fk} was not independently verified: {fc['verification_report']}"

    full_sel = [
        primary_key,
        *factor_child_keys,
        factor_link_cand["candidate_key"],
        next(c["candidate_key"] for c in det_v["candidates"] if c["kind"] == "entity"),
        ev_cand["candidate_key"],
    ]
    good_prev = await preview_publish_impact(db_session, workspace_id=ws["id"], selected_candidate_keys=full_sel)
    assert good_prev["can_publish"] is True, good_prev["blockers"]
    pub = await publish_workspace_candidates(
        db_session, workspace_id=ws["id"], selected_candidate_keys=full_sel,
        expected_revision=det_v["revision"], request_id="case_m_pub_1", actor="builder",
    )
    assert pub["ok"] is True

    # Confirm ALL 3 metrics exist in live SemanticMetric AND links point to real live metrics!
    live_keys = {m.key for m in (await db_session.execute(select(SemanticMetric))).scalars().all()}
    assert {primary_key, *factor_child_keys}.issubset(live_keys)
    live_ent = (await db_session.execute(select(CanonicalEntity))).scalar_one()
    assert live_ent.event_bindings[0]["event_type_column"] == "event_type"

    # 3. Create per-line watch -> check 2026-11-18 (legitimate split rows!) -> MUST be 72.22% & NORMAL (NOT 48.15% blocked!)
    wd = await create_watch_draft_from_modeling(
        db_session, workspace_id=ws["id"], candidate_key=primary_key, name="L01-L04逐线TEEP",
        scope={}, explicit_all_scope=True,
        monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True},
        actor="biz",
    )
    w_id = wd["watch"]["id"]
    await transition_watch_state(db_session, watch_id=w_id, target_state="shadow", expected_revision=int(wd["watch"]["revision"]))

    chk_18 = await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-18", trigger_kind="manual")
    l01_18 = next(r for r in chk_18["subject_results"] if r["scope"].get("line_code") == "L01")
    assert l01_18["gate_status"] == "normal", f"2026-11-18 split shift was falsely blocked: {l01_18}"
    obs_18 = (
        await db_session.execute(
            select(MetricObservation).where(MetricObservation.watch_id == w_id, MetricObservation.period_end == "2026-11-18")
        )
    ).scalars().all()
    assert all(o.gate_status == "normal" and o.metric_value == pytest.approx(72.22, abs=0.05) for o in obs_18)

    # 4. Run 2026-11-29 + 2026-11-30 -> ONLY L01 breaches & runs FULL grounded attribution!
    await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-29", trigger_kind="manual")
    chk_30 = await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-30", trigger_kind="manual")
    assert chk_30["ok"] is True

    # Run full diagnosis directly on L01 2026-11-23 -> 2026-11-30 to verify EVERY Section 2 business requirement!
    diag = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=primary_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            reconcile_spec=wd["watch"]["draft_config"].get("reconcile_spec"),
        ),
    )
    assert diag["ok"] is True
    # A. Verified facts (72.22% -> 62.22%, -10.00pp, theory=180, scrap=4, gross=134->116, net=130->112)
    rec = diag["reconciliation"]
    assert float(rec["base"]["value"]) == pytest.approx(72.22, abs=0.05)
    assert float(rec["target"]["value"]) == pytest.approx(62.22, abs=0.05)
    assert float(rec["delta"]) == pytest.approx(-10.0, abs=0.05)
    assert float(rec["base"]["gross_numerator"]) == pytest.approx(134.0, abs=0.1)
    assert float(rec["target"]["gross_numerator"]) == pytest.approx(116.0, abs=0.1)
    assert float(rec["base"]["numerator"]) == pytest.approx(130.0, abs=0.1)
    assert float(rec["target"]["numerator"]) == pytest.approx(112.0, abs=0.1)
    assert float(rec["base"]["denominator"]) == pytest.approx(180.0, abs=0.1)
    assert float(rec["target"]["denominator"]) == pytest.approx(180.0, abs=0.1)
    assert float(rec["base"]["deduction"]) == pytest.approx(4.0, abs=0.1)
    assert float(rec["target"]["deduction"]) == pytest.approx(4.0, abs=0.1)

    # B. Published closed factor decomposition actually executed!
    fdec = diag["factor_decomposition"]
    assert fdec is not None and fdec.get("performed") is True and fdec.get("closure_verified") is True
    assert len(fdec.get("factors") or []) == 2

    # C. Shift breakdown pinpoints NIGHT (~-8.89pp) vs DAY (~-1.11pp) WITHOUT faking shift scrap allocation!
    shift_bd = next((b for b in (diag.get("dimension_breakdowns") or []) if b.get("dimension_key") == "shift_code"), None)
    assert shift_bd is not None and shift_bd.get("closure_verified") is True
    by_sh = {str(it["slice"]).upper(): it for it in (shift_bd.get("top_items") or [])}
    assert "NIGHT" in by_sh and "DAY" in by_sh
    assert float(by_sh["NIGHT"]["contribution"]) == pytest.approx(-8.89, abs=0.15)
    assert float(by_sh["DAY"]["contribution"]) == pytest.approx(-1.11, abs=0.15)
    unalloc = shift_bd.get("unallocated_deduction")
    assert unalloc is not None and unalloc.get("allocated_to_slices") is False
    assert float(unalloc["contribution"]) == pytest.approx(0.0, abs=0.05)

    # D. Real EQUIPMENT_STOP event + verbatim summary ("发泡主泵压力波动导致夜班停机 48 分钟") found (NEVER F01!)
    ev_assocs = diag["conclusions"]["evidenced_associations"]
    stop_ev = next((e for e in ev_assocs if e.get("event_type") == "EQUIPMENT_STOP"), None)
    assert stop_ev is not None, f"EQUIPMENT_STOP missing from evidenced_associations: {ev_assocs}"
    assert "发泡主泵压力波动导致夜班停机 48 分钟" in json.dumps(stop_ev, ensure_ascii=False)
    assert not any(e.get("event_type") == "F01" for e in ev_assocs)
    assert diag["conclusions"]["pending_verification"]

    # E. Causal control test: removing EQUIPMENT_STOP keeps ALL numbers identical & clears event clue!
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM mfg_line_events WHERE event_type = 'EQUIPMENT_STOP'")
    diag_no_ev = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=primary_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            reconcile_spec=wd["watch"]["draft_config"].get("reconcile_spec"),
        ),
    )
    assert float(diag_no_ev["reconciliation"]["delta"]) == pytest.approx(-10.0, abs=0.05)
    assert not any(e.get("event_type") == "EQUIPMENT_STOP" for e in diag_no_ev["conclusions"]["evidenced_associations"])


@pytest.mark.asyncio
async def test_p0c_case_n_logistics_factors_events_and_deep_wh01_attribution(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = tmp_path / "case_n_sla.db"
    _build_blank_logistics_70d_db(db_path)
    ds = await _register_with_schema(db_session, name="case_n_sla_ds", db_path=db_path)

    ws = await create_workspace(db_session, name="Case N 仓配完整归因", domain_label="仓配物流", source_ids=[ds.id], owner="ops")
    docx_sla = _make_docx_bytes([
        "物流部订单准时履约率 SLA = 准时送达订单数 delivered_on_time / 总订单数 total_orders × 100%。",
        "数学构成因子：出库准时率（dispatched_on_time / total_orders）× 干线送达准时率（delivered_on_time / dispatched_on_time）。承运异常事件按仓库与统计期关联，待现场核实。",
    ])
    xlsx_sla = _make_xlsx_bytes(
        "SLA日报",
        ["period", "region_code", "warehouse_code", "expected_value"],
        [
            ["2026-11-23", "EAST", "WH01", 95.0],
            ["2026-11-23", "SOUTH", "WH02", 95.0],
            ["2026-11-30", "EAST", "WH01", 85.0],
            ["2026-11-30", "SOUTH", "WH02", 95.0],
        ],
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver") as client:
        for fn, blob, role in [("sla.docx", docx_sla, "business_spec"), ("sla.xlsx", xlsx_sla, "reference_answer")]:
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if fn.endswith(".xlsx") else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            r = await client.post(
                f"/api/modeling/workspaces/{ws['id']}/documents/upload",
                data={"doc_role": role},
                files={"file": (fn, blob, mime)},
            )
            assert r.status_code == 201

    det = await run_workspace_analysis(db_session, ws["id"], actor="ops")
    for q in det["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session, workspace_id=ws["id"], question_id=q["id"],
                action="answer", expected_revision=q["revision"], actor="ops",
                selected_option=q["recommended_option"], reason="确认",
            )
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)

    # 1. Event type MUST be 'event_type' (NEVER 'region_code'!)
    ev_cand = next(c for c in det_v["candidates"] if c["kind"] == "event_binding")
    assert ev_cand["payload"]["technical"]["event_type_column"] == "event_type"

    # 2. Publish primary SLA + BOTH verified factor children + factor_link + entity + event_binding
    metric_cands = [c for c in det_v["candidates"] if c["kind"] == "metric"]
    primary_key = metric_cands[0]["candidate_key"]
    fl_cand = next(c for c in det_v["candidates"] if c["kind"] == "factor_link")
    f_children = fl_cand["payload"]["factor_metric_keys"]
    full_sel = [
        primary_key,
        *f_children,
        fl_cand["candidate_key"],
        next(c["candidate_key"] for c in det_v["candidates"] if c["kind"] == "entity"),
        ev_cand["candidate_key"],
    ]
    pub = await publish_workspace_candidates(
        db_session, workspace_id=ws["id"], selected_candidate_keys=full_sel,
        expected_revision=det_v["revision"], request_id="case_n_pub_1", actor="builder",
    )
    assert pub["ok"] is True

    # 3. Diagnose WH01 2026-11-23 -> 2026-11-30: 95% -> 85% (-10pp), JD own -20pp / contribution -10pp, SF 0pp, CARRIER_DELAY found!
    pm_v = metric_cands[0]
    diag = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key=primary_key,
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"region_code": "EAST", "warehouse_code": "WH01"},
            reconcile_spec=pm_v["payload"]["technical"].get("reconcile_spec"),
        ),
    )
    assert diag["ok"] is True
    assert float(diag["reconciliation"]["delta"]) == pytest.approx(-10.0, abs=0.05)
    assert diag["factor_decomposition"]["performed"] is True
    assert diag["factor_decomposition"]["closure_verified"] is True
    assert len(diag["factor_decomposition"]["factors"]) == 2
    car_bd = next((b for b in (diag.get("dimension_breakdowns") or []) if b.get("dimension_key") == "carrier_code"), None)
    assert car_bd is not None and car_bd.get("closure_verified") is True
    by_c = {str(it["slice"]).upper(): it for it in (car_bd.get("top_items") or [])}
    assert float(by_c["JD"]["own_delta"]) == pytest.approx(-20.0, abs=0.1)
    assert float(by_c["JD"]["contribution"]) == pytest.approx(-10.0, abs=0.1)
    assert float(by_c["SF"]["contribution"]) == pytest.approx(0.0, abs=0.1)
    ev_assocs = diag["conclusions"]["evidenced_associations"]
    assert any(e.get("event_type") == "CARRIER_DELAY" for e in ev_assocs)
    assert not any(e.get("event_type") == "EAST" for e in ev_assocs)
    assert diag["conclusions"]["pending_verification"]


# ---------------------------------------------------------------------------
# P1 · Case O: Arbitrary Customer Column Names + AI/Human Mapping + Missing-Mapping UX
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heterogeneous_heterogeneous_column_names_and_ai_mapping(
    db_session: AsyncSession, tmp_path: Path
):
    # Variant 1: Renamed columns (`biz_day`, `accepted_qty`, `max_by_team`) documented in Word spec!
    db_path = tmp_path / "case_o_renamed.db"
    _build_blank_mfg_60d_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN stat_date TO biz_day")
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN good_racks TO accepted_qty")
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN theory_racks_shift TO max_by_team")
    ds = await _register_with_schema(db_session, name="case_o_ds", db_path=db_path)

    ws = await create_workspace(db_session, name="Case O 异构字段映射", domain_label="制造", source_ids=[ds.id], owner="biz")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="异构字段规范",
        raw_text=(
            "统计日期 biz_day，分子为良品模架 accepted_qty 扣除按生产发生日 prod_date 的报废模架 scrap_racks。"
            "产线 TEEP 分母为按班次理论满载模架 max_by_team。同日多行拆单须按班次预聚合。夜班归入开班日。"
        ),
        actor="biz",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立日报",
        doc_role="reference_answer",
        raw_bytes=_make_xlsx_bytes(
            "独立核算",
            ["period", "factory_code", "line_code", "expected_value"],
            [["2026-11-23", "F01", "L01", 72.22], ["2026-11-30", "F01", "L01", 62.22]],
        ),
        filename="ref.xlsx",
        actor="biz",
    )
    det = await run_workspace_analysis(db_session, ws["id"], actor="biz")
    metrics = [c for c in det["candidates"] if c["kind"] == "metric"]
    assert len(metrics) >= 1, "Renamed columns documented in spec MUST synthesize executable metric!"
    pm = metrics[0]
    assert pm["verification_status"] == "verified"
    assert pm["verification_report"]["coverage"]["verified_count"] == 2

    # Variant 2: Totally opaque column names (`col_a`, `col_b`, `col_c`) with NO mention in spec ->
    # MUST NOT emit 0 metrics + 4 dangling orphan questions; MUST emit actionable mapping question,
    # AND providing AI validated concept_mappings MUST drive executable blueprint synthesis!
    db_opaque = tmp_path / "case_o_opaque.db"
    conn = sqlite3.connect(db_opaque)
    conn.executescript(
        """
        CREATE TABLE custom_ops_t (
            row_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            col_d TEXT NOT NULL,
            unit_k TEXT NOT NULL,
            col_n REAL NOT NULL,
            col_m REAL NOT NULL
        );
        INSERT INTO custom_ops_t (col_d, unit_k, col_n, col_m) VALUES
            ('2026-11-23', 'U1', 80.0, 100.0),
            ('2026-11-24', 'U1', 70.0, 100.0);
        """
    )
    conn.commit()
    conn.close()
    ds_op = await _register_with_schema(db_session, name="case_o_opaque_ds", db_path=db_opaque)
    ws_op = await create_workspace(db_session, name="Case O 匿名列", domain_label="通用", source_ids=[ds_op.id], owner="biz")
    await add_source_document(
        db_session, workspace_id=ws_op["id"], title="模糊规范",
        raw_text="本指标统计各单元每日达成率（%），按业务日汇总。", actor="biz",
    )
    det_off = await run_workspace_analysis(db_session, ws_op["id"], actor="biz", injected_model=None)
    # Offline opaque columns -> actionable mapping question, NOT 4 orphan TEEP questions!
    q_keys_off = [q["question_key"] for q in det_off["questions"]]
    assert "schema_field_mapping_required" in q_keys_off
    assert "cross_day_shift_attribution" not in q_keys_off

    # With validated AI concept_mappings -> actually drives blueprint & produces executable metric (80.0% / 70.0%)!
    class _OpaqueMapperLLM:
        async def ainvoke(self, messages):
            return SimpleNamespace(
                content=json.dumps({
                    "terms": [{"term": "达成率", "definition": "单元每日达成率", "quote": "本指标统计各单元每日达成率", "doc_title": "模糊规范"}],
                    "metric_proposals": [{
                        "metric_name": "单元达成率",
                        "business_summary": "col_n / col_m",
                        "unit": "%",
                        "quote": "本指标统计各单元每日达成率",
                        "concept_mappings": [
                            {"concept": "日期", "table": "custom_ops_t", "column": "col_d", "confidence": 0.95, "reason": "日期列"},
                            {"concept": "分子", "table": "custom_ops_t", "column": "col_n", "confidence": 0.92, "reason": "达成量"},
                            {"concept": "分母", "table": "custom_ops_t", "column": "col_m", "confidence": 0.92, "reason": "目标总量"},
                            {"concept": "对象", "table": "custom_ops_t", "column": "unit_k", "confidence": 0.90, "reason": "单元编码"},
                        ],
                    }],
                    "conflicts": [],
                }, ensure_ascii=False)
            )

    det_ai = await run_workspace_analysis(db_session, ws_op["id"], actor="biz", injected_model=_OpaqueMapperLLM())
    ai_metrics = [c for c in det_ai["candidates"] if c["kind"] == "metric"]
    assert len(ai_metrics) >= 1
    assert ai_metrics[0]["verification_report"]["comparisons"][0]["candidate_value"] in (80.0, 70.0)


# ---------------------------------------------------------------------------
# Additional Adversarial & Boundary Regressions:
# - Split-row anti-examples (conflicting capacity 90 vs 120, duplicate ETL, missing shift, zero denom)
# - Case L multi-watch mid-migration crash recovery (zero duplicate v3)
# - P1 explicit field-mappings API on opaque schema + unseen customer rename set + dangling link audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0b_split_row_negative_anti_examples_hard_blocked(db_session: AsyncSession, tmp_path: Path):
    from app.monitoring.reconcile import reconcile_metric_periods

    db_path = tmp_path / "split_neg.db"
    _build_blank_mfg_60d_db(db_path)
    ds = await _register_with_schema(db_session, name="split_neg_ds", db_path=db_path)
    ws = await create_workspace(db_session, name="Split-Row 反例", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="规范",
        raw_text="制造部 TEEP：分子 good_racks 扣减按生产发生日 prod_date 的 scrap_racks，分母按班次理论满载 theory_racks_shift 预聚合。",
        actor="tester",
    )
    det = await run_workspace_analysis(db_session, ws["id"], actor="tester")
    for q in det["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session, workspace_id=ws["id"], question_id=q["id"],
                action="answer", expected_revision=q["revision"], actor="biz",
                selected_option=q["recommended_option"], reason="ok",
            )
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    pm = next(c for c in det_v["candidates"] if c["kind"] == "metric")
    spec = dict(pm["payload"]["technical"]["reconcile_spec"])
    await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[pm["candidate_key"]],
        expected_revision=det_v["revision"],
        request_id="neg_pub_1",
        actor="builder",
    )
    live_m = await get_metric(db_session, pm["candidate_key"])

    # Baseline: legitimate split-row 2026-11-18 MUST pass cleanly (72.22%)!
    rec_ok = await reconcile_metric_periods(
        db_session, metric=live_m, source=ds,
        base_period="2026-11-11", target_period="2026-11-18",
        scope={"factory_code": "F01", "line_code": "L01"},
        reconcile_spec=spec,
    )
    assert rec_ok.blocks_attribution is False
    assert float(rec_ok.target.value) == pytest.approx(72.22, abs=0.05)

    # Anti-example 1: Conflicting shift capacity (90 vs 120 in SAME shift on 2026-11-18) -> HARD BLOCK!
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE mfg_shift_prod SET theory_racks_shift = 120 "
            "WHERE stat_date='2026-11-18' AND line_code='L01' AND shift_code='DAY' AND shift_start_ts='2026-11-18 14:00:00'"
        )
    rec_conf = await reconcile_metric_periods(
        db_session, metric=live_m, source=ds,
        base_period="2026-11-11", target_period="2026-11-18",
        scope={"factory_code": "F01", "line_code": "L01"},
        reconcile_spec=spec,
    )
    assert rec_conf.blocks_attribution is True
    assert rec_conf.trust_level == "blocked_calc_error"
    assert any(b.code == "conflicting_grain_capacity" for b in rec_conf.blockers)

    # Restore 90, then Anti-example 2: Genuine duplicate ETL ingestion (identical shift_start_ts & shift_end_ts) -> HARD BLOCK!
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE mfg_shift_prod SET theory_racks_shift = 90 "
            "WHERE stat_date='2026-11-18' AND line_code='L01' AND shift_code='DAY' AND shift_start_ts='2026-11-18 14:00:00'"
        )
        conn.execute(
            "INSERT INTO mfg_shift_prod (stat_date,factory_code,line_code,shift_code,shift_start_ts,shift_end_ts,good_racks,planned_racks,theory_racks_shift,full_day_theory_racks) "
            "VALUES ('2026-11-18','F01','L01','DAY','2026-11-18 08:00:00','2026-11-18 14:00:00',34,42,90,180)"
        )
    rec_dup = await reconcile_metric_periods(
        db_session, metric=live_m, source=ds,
        base_period="2026-11-11", target_period="2026-11-18",
        scope={"factory_code": "F01", "line_code": "L01"},
        reconcile_spec=spec,
    )
    assert rec_dup.blocks_attribution is True
    assert rec_dup.trust_level == "blocked_calc_error"
    assert any(b.code == "duplicate_grain_rows" for b in rec_dup.blockers)

    # Clean up duplicate row, then Anti-example 3: Zero denominator (theory_racks_shift = 0) -> HARD BLOCK!
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM mfg_shift_prod WHERE id = (SELECT MAX(id) FROM mfg_shift_prod)")
        conn.execute(
            "UPDATE mfg_shift_prod SET theory_racks_shift = 0 "
            "WHERE stat_date='2026-11-17' AND line_code='L01' AND shift_code='NIGHT'"
        )
    rec_zero = await reconcile_metric_periods(
        db_session, metric=live_m, source=ds,
        base_period="2026-11-10", target_period="2026-11-17",
        scope={"factory_code": "F01", "line_code": "L01"},
        reconcile_spec=spec,
    )
    assert rec_zero.blocks_attribution is True
    assert any(b.code in ("missing_required_parameter", "zero_denominator") for b in rec_zero.blockers)

    # Anti-example 4: Missing expected sub-grain (missing NIGHT shift) -> HARD BLOCK!
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM mfg_shift_prod WHERE stat_date='2026-11-16' AND line_code='L01' AND shift_code='NIGHT'")
    spec_sub = {**spec, "sub_grain_column": "shift_code", "expected_sub_grains": ["DAY", "NIGHT"]}
    rec_miss = await reconcile_metric_periods(
        db_session, metric=live_m, source=ds,
        base_period="2026-11-09", target_period="2026-11-16",
        scope={"factory_code": "F01", "line_code": "L01"},
        reconcile_spec=spec_sub,
    )
    assert rec_miss.blocks_attribution is True
    assert rec_miss.trust_level == "blocked_insufficient_data"
    assert any(b.code == "incomplete_period" for b in rec_miss.blockers)


@pytest.mark.asyncio
async def test_p0d_case_l_multi_watch_mid_migration_crash_recovery(db_session: AsyncSession, tmp_path: Path, monkeypatch):
    from app.monitoring import store as mon_store

    db_path = tmp_path / "case_l_multi.db"
    _build_blank_mfg_60d_db(db_path)
    ds = await _register_with_schema(db_session, name="l_multi_ds", db_path=db_path)
    await create_metric(
        db_session,
        {
            "key": "mw_teep",
            "name": "旧版 TEEP",
            "unit": "%",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "table_name": "mfg_shift_prod",
            "sql_template": (
                "SELECT {{select_dims}} ROUND(SUM(good_racks) * 100.0 / NULLIF(SUM(theory_racks_shift), 0), 2) AS value "
                "FROM mfg_shift_prod WHERE 1=1 {{and_where}} {{group_by}} {{order_by}}"
            ),
            "date_column": "stat_date",
            "dimensions": [
                {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                {"key": "line_code", "label": "产线", "column": "line_code"},
                {"key": "shift_code", "label": "班次", "column": "shift_code"},
            ],
            "default_time_grain": "day",
            "status": "enabled",
        },
        actor="seed",
    )
    w_ids: list[str] = []
    for lcode in ("L01", "L02"):
        w = await create_watch(
            db_session,
            name=f"监控 {lcode}",
            metric_key="mw_teep",
            owner="tester",
            draft_config={
                "metric_key": "mw_teep",
                "grain": "day",
                "timezone": "Asia/Shanghai",
                "scope": {"factory_code": "F01", "line_code": lcode},
                "explicit_all_scope": False,
                "baseline": {"kind": "same_weekday_prev_week"},
                "rule": {"direction": "down", "change_unit": "pp", "drop_pp": 3.0, "consecutive": 2},
                "schedule": {"cron": "0 8 * * *", "on_data_update": False},
                "notifications": [],
            },
        )
        v1 = await create_watch_version(db_session, watch_id=w["id"], expected_revision=int(w["revision"]), config=None, actor="tester")
        await transition_watch_state(db_session, watch_id=w["id"], expected_revision=int(v1["watch_revision"]), target_state="shadow")
        w_ids.append(w["id"])

    ws = await create_workspace(db_session, name="Multi-Watch Recovery", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="规范",
        raw_text="分子 good_racks 扣减按生产发生日 prod_date 归属的 scrap_racks，分母 theory_racks_shift 预聚合。",
        actor="tester",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="日报",
        doc_role="reference_answer",
        raw_bytes=_make_xlsx_bytes("核对", ["period", "factory_code", "line_code", "expected_value"], [["2026-11-23", "F01", "L01", 72.22], ["2026-11-30", "F01", "L01", 62.22]]),
        filename="mw.xlsx",
        actor="tester",
    )
    det = await run_workspace_analysis(db_session, ws["id"], actor="tester")
    for q in det["questions"]:
        await resolve_modeling_question(db_session, workspace_id=ws["id"], question_id=q["id"], action="answer", expected_revision=q["revision"], actor="biz", selected_option=q["recommended_option"], reason="ok")
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)

    # Fault injection: Watch #1 completes completely, Watch #2 fails AFTER v2 create & BEFORE activation!
    real_trans = mon_store.transition_watch_state
    trans_calls = 0

    async def _fail_on_second_watch(*args, **kwargs):
        nonlocal trans_calls
        trans_calls += 1
        if trans_calls == 2:
            raise RuntimeError("injected_watch2_mid_migration_crash")
        return await real_trans(*args, **kwargs)

    monkeypatch.setattr(mon_store, "transition_watch_state", _fail_on_second_watch)
    pub_params = dict(
        workspace_id=ws["id"],
        selected_candidate_keys=["mw_teep"],
        expected_revision=det_v["revision"],
        request_id="mw_crash_req",
        actor="builder",
        watch_migration_mode="migrate_selected",
        selected_watch_ids=w_ids,
    )
    with pytest.raises(RuntimeError, match="injected_watch2_mid_migration_crash"):
        await publish_workspace_candidates(db_session, **pub_params)

    # Restore and retry same request_id -> Watch #1 untouched (2 versions), Watch #2 completes at v2 (NO duplicate v3!)
    monkeypatch.setattr(mon_store, "transition_watch_state", real_trans)
    res_rec = await publish_workspace_candidates(db_session, **pub_params)
    assert res_rec["ok"] is True and res_rec["status"] == "committed"
    for wid in w_ids:
        w_obj = await db_session.get(MetricWatch, wid)
        vers = (await db_session.execute(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == wid).order_by(MetricWatchVersion.version.asc()))).scalars().all()
        assert [v.version for v in vers] == [1, 2], f"Watch {wid} must have ONLY v1 & v2, got {[v.version for v in vers]}"
        assert w_obj.active_version == 2
        assert w_obj.metric_key == "mw_teep_v2"


@pytest.mark.asyncio
async def test_modeling_explicit_field_mappings_unseen_rename_and_dangling_audit(db_session: AsyncSession, tmp_path: Path):
    from app.modeling.analyzer import save_workspace_field_mappings
    from app.modeling.publisher import audit_dangling_metric_links

    # 1. Opaque customer table (`c_dt`, `c_obj`, `c_sub`, `c_g`, `c_t`) solved via explicit field-mappings API (offline!)
    db_op = tmp_path / "opaque_explicit.db"
    with sqlite3.connect(db_op) as conn:
        conn.execute("CREATE TABLE raw_kpi (id INTEGER PRIMARY KEY, c_dt TEXT, c_obj TEXT, c_sub TEXT, c_g REAL, c_t REAL)")
        for d, g1, g2 in [("2026-11-23", 65.0, 65.0), ("2026-11-30", 65.0, 47.0)]:
            conn.execute("INSERT INTO raw_kpi (c_dt, c_obj, c_sub, c_g, c_t) VALUES (?, 'U01', 'S1', ?, 90)", (d, g1))
            conn.execute("INSERT INTO raw_kpi (c_dt, c_obj, c_sub, c_g, c_t) VALUES (?, 'U01', 'S2', ?, 90)", (d, g2))
    ds = await _register_with_schema(db_session, name="opaque_explicit_ds", db_path=db_op)
    ws = await create_workspace(db_session, name="显式字段映射", domain_label="自定义行业", source_ids=[ds.id], owner="tester")
    await add_source_document(db_session, workspace_id=ws["id"], title="说明", raw_text="按设备统计每日达成率。", actor="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="参考",
        doc_role="reference_answer",
        raw_bytes=_make_xlsx_bytes("核对", ["period", "c_obj", "expected_value"], [["2026-11-23", "U01", 72.22], ["2026-11-30", "U01", 62.22]]),
        filename="op.xlsx",
        actor="tester",
    )
    det0 = await run_workspace_analysis(db_session, ws["id"], actor="tester")
    assert any(q["question_key"] == "schema_field_mapping_required" for q in det0["questions"])

    # Builder saves explicit field mappings -> immediately synthesizes, verifies & publishes!
    det1 = await save_workspace_field_mappings(
        db_session,
        ws["id"],
        column_roles={
            "date_column": "c_dt",
            "numerator_column": "c_g",
            "denominator_column": "c_t",
            "object_column": "c_obj",
            "subgrain_column": "c_sub",
            "denominator_is_capacity_ceiling": True,
        },
        actor="builder",
        reanalyze=True,
    )
    ms = [c for c in det1["candidates"] if c["kind"] == "metric"]
    assert len(ms) == 1
    assert ms[0]["verification_status"] == "verified"
    pub = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[ms[0]["candidate_key"]],
        expected_revision=det1["revision"],
        request_id="op_explicit_pub",
        actor="builder",
    )
    assert pub["ok"] is True
    assert await audit_dangling_metric_links(db_session) == []

    # 2. Unseen second customer rename set (`work_day`, `pass_units`, `shift_quota`) documented in spec -> auto-synthesizes!
    db_r2 = tmp_path / "unseen_rename.db"
    _build_blank_mfg_60d_db(db_r2)
    with sqlite3.connect(db_r2) as conn:
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN stat_date TO work_day")
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN good_racks TO pass_units")
        conn.execute("ALTER TABLE mfg_shift_prod RENAME COLUMN theory_racks_shift TO shift_quota")
    ds2 = await _register_with_schema(db_session, name="unseen_rename_ds", db_path=db_r2)
    ws2 = await create_workspace(db_session, name="第二套改名客户", domain_label="制造", source_ids=[ds2.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws2["id"],
        title="第二客户规范",
        raw_text="统计日期 work_day，分子为合格产出 pass_units 扣除按生产发生日 prod_date 归属的报废 scrap_racks，分母为班次理论产能 shift_quota（按班次预聚合）。",
        actor="tester",
    )
    await add_source_document(
        db_session,
        workspace_id=ws2["id"],
        title="第二客户核对表",
        doc_role="reference_answer",
        raw_bytes=_make_xlsx_bytes("核对", ["period", "factory_code", "line_code", "expected_value"], [["2026-11-18", "F01", "L01", 72.22], ["2026-11-23", "F01", "L01", 72.22], ["2026-11-30", "F01", "L01", 62.22]]),
        filename="r2.xlsx",
        actor="tester",
    )
    det_r2 = await run_workspace_analysis(db_session, ws2["id"], actor="tester")
    ms2 = [c for c in det_r2["candidates"] if c["kind"] == "metric"]
    assert len(ms2) >= 1
    assert ms2[0]["verification_status"] == "verified"
    assert ms2[0]["verification_report"]["coverage"]["verified_count"] == 3
