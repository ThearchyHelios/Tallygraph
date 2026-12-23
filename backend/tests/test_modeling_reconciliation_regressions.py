"""Reconcile business rules with reference data, then publish, migrate and roll back.

Verification exercises the generated queries without injecting reference SQL.
"""
from __future__ import annotations

from datetime import date, datetime
from io import BytesIO
from pathlib import Path
import sqlite3
from typing import Any
from unittest.mock import patch

import httpx
import openpyxl
import pytest
from docx import Document
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.entities import list_entities
from app.data.semantic_metrics import create_metric, get_metric
from app.db.base import Base, SessionLocal, engine as app_engine, new_id
from app.db.models import DataSource
from app.db.models_modeling import ModelingCandidate, ModelingPublishSnapshot, ModelingSourceDoc
from app.db.models_monitoring import MetricWatch
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from app.modeling.analyzer import (
    add_source_document,
    create_workspace,
    get_workspace_detail,
    run_workspace_analysis,
)
from app.modeling.maintenance import scan_maintenance_drift
from app.modeling.publisher import (
    preview_publish_impact,
    publish_workspace_candidates,
    rollback_publish_snapshot,
)
from app.modeling.questions import resolve_modeling_question
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.ai_runtime import parse_nl_watch_draft
from app.monitoring.demo import DEMO_TEEP_SOURCE_NAME, init_isolated_demo_env
from app.monitoring.store import (
    MonitoringValidationError,
    create_watch,
    create_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import execute_watch_check
from tests.test_modeling_e2e import _create_reconciliation_sqlite, _register_sqlite_ds


@pytest.fixture
async def db_session(tmp_path: Path):
    """Per-test isolated SQLite app DB (zero `Base.metadata.drop_all` on shared engine)."""
    from tests.appdb import isolated_sqlite_app_db

    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


async def _register_with_schema(session: AsyncSession, *, name: str, db_path: Path) -> DataSource:
    ds = await _register_sqlite_ds(session, name=name, db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        tables = {}
        for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            cols = [{"name": r[1], "type": r[2]} for r in conn.execute(f"PRAGMA table_info({tbl})")]
            tables[tbl] = {"columns": cols}
    ds.schema_cache = {"tables": tables}
    await session.commit()
    await session.refresh(ds)
    return ds


# ---------------------------------------------------------------------------
# Case B: Per-Object Reference Matching, Order Invariance, Conflicts & Stale Gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_object_reconciliation_and_publish_gating(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    # Set F01/L02 to 500 good_racks/shift -> 1000/1800 = 55.56%, and add cross-factory F02/L01 = 550 -> 1100/1800 = 61.11%
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE line_shift_prod SET good_racks = 500.0 WHERE factory_code = 'F01' AND object_id = 'L02'")
        conn.executemany(
            "INSERT INTO line_shift_prod VALUES (?,?,?,?,?,?,?,?)",
            [
                ("2026-11-23", "F02", "L01", "DAY", 550.0, 900.0, 1800.0, 760.0),
                ("2026-11-23", "F02", "L01", "NIGHT", 550.0, 900.0, 1800.0, 760.0),
            ],
        )
    ds = await _register_with_schema(db_session, name="object_teep", db_path=db_path)

    correct_sql = (
        "SELECT stat_date AS period, ROUND(SUM(good_racks) * 100.0 / NULLIF(SUM(theory_racks_shift), 0), 2) AS value "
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
            "dimensions": [
                {"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")
            ],
        },
    )

    async def _run_case(title: str, rows: list[dict[str, Any]]):
        ws = await create_workspace(db_session, name=title, domain_label="制造", source_ids=[ds.id], owner="tester")
        await add_source_document(
            db_session,
            workspace_id=ws["id"],
            title="独立日报",
            doc_role="reference_answer",
            structured_tables=[{"sheet": "teep", "headers": list(rows[0].keys()), "rows": rows}],
            actor="tester",
        )
        det = await run_workspace_analysis(db_session, ws["id"], actor="tester")
        impact = await preview_publish_impact(
            db_session, workspace_id=ws["id"], selected_candidate_keys=["legacy_teep"]
        )
        cand = next(c for c in det["candidates"] if c["candidate_key"] == "legacy_teep")
        return ws["id"], det, cand, impact

    # 1. Both L01 (72.22%) and L02 (55.56%) on same day -> MUST PASS regardless of row order!
    r_l01 = {"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": "72.22%"}
    r_l02 = {"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L02", "expected_value": 55.56}
    r_f02 = {"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F02", "object_id": "L01", "expected_value": 61.11}

    ws_ok, _, cand_ok, imp_ok = await _run_case("多线全对", [r_l01, r_l02, r_f02])
    assert cand_ok["verification_status"] == "verified"
    assert imp_ok["can_publish"] is True
    assert len(cand_ok["verification_report"]["comparisons"]) == 3

    _, _, cand_swap, imp_swap = await _run_case("交换行序", [r_f02, r_l02, r_l01])
    assert cand_swap["verification_status"] == "verified"
    assert imp_swap["can_publish"] is True

    # 2. Second row wrong (L02 set to 72.22%) -> MUST FAIL & block both preview AND publish!
    r_l02_bad = {**r_l02, "expected_value": 72.22}
    ws_bad2, det_bad2, cand_bad2, imp_bad2 = await _run_case("第二行错误", [r_l01, r_l02_bad])
    assert cand_bad2["verification_status"] == "failed"
    assert imp_bad2["can_publish"] is False
    bad_rows = [c for c in cand_bad2["verification_report"]["comparisons"] if c["status"] == "failed"]
    assert len(bad_rows) == 1
    assert bad_rows[0]["scope"] == {"factory_code": "F01", "object_id": "L02"}
    assert "Row3" in bad_rows[0]["reference_source"]
    with pytest.raises(MonitoringValidationError):
        await publish_workspace_candidates(
            db_session,
            workspace_id=ws_bad2,
            selected_candidate_keys=["legacy_teep"],
            expected_revision=det_bad2["revision"],
            request_id="pub_bad_row2",
            actor="tester",
        )

    # 3. First row wrong (L01 set to 10.0%) -> MUST FAIL!
    r_l01_bad = {**r_l01, "expected_value": 10.0}
    _, _, cand_bad1, imp_bad1 = await _run_case("首行错误", [r_l01_bad, r_l02])
    assert cand_bad1["verification_status"] == "failed"
    assert imp_bad1["can_publish"] is False

    # 4. Duplicate conflicting reference rows for same key -> MUST FAIL with conflict!
    _, _, cand_dup, imp_dup = await _run_case("重复冲突行", [r_l01, {**r_l01, "expected_value": 70.0}])
    assert cand_dup["verification_status"] == "failed"
    assert imp_dup["can_publish"] is False
    assert any(c["status"] == "conflict" for c in cand_dup["verification_report"]["comparisons"])

    # 5. Missing period in DB -> MUST FAIL (missing required reference item!)
    r_missing = {**r_l01, "period": "2026-11-29"}
    _, _, cand_miss, imp_miss = await _run_case("缺数行", [r_l01, r_missing])
    assert cand_miss["verification_status"] == "failed"
    assert imp_miss["can_publish"] is False

    # 6. Modifying candidate after verification MUST invalidate verification until re-verified!
    cand_row = (
        await db_session.execute(
            select(ModelingCandidate).where(
                ModelingCandidate.workspace_id == ws_ok,
                ModelingCandidate.candidate_key == "legacy_teep",
            )
        )
    ).scalar_one()
    cand_row.payload = {
        **cand_row.payload,
        "technical": {**cand_row.payload["technical"], "sql_template": correct_sql + " /* edited */"},
    }
    await db_session.commit()
    imp_stale = await preview_publish_impact(
        db_session, workspace_id=ws_ok, selected_candidate_keys=["legacy_teep"]
    )
    assert imp_stale["can_publish"] is False
    assert any(b["code"] in ("verification_stale", "verification_unverified") for b in imp_stale["blockers"])


# ---------------------------------------------------------------------------
# Cases C, D, E: Version Coexistence, Atomic/Recoverable Migration & Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_version_coexistence_migration_interruption_and_rollback(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    ds = await _register_with_schema(db_session, name="migration_teep", db_path=db_path)

    buggy_sql = (
        "SELECT stat_date AS period, "
        "ROUND((SUM(good_racks) - (SELECT COALESCE(SUM(scrap_racks), 0) FROM scrap_log)) * 100.0 "
        "/ NULLIF(SUM(full_day_theory_racks), 0), 2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    fixed_sql = (
        "SELECT stat_date AS period, "
        "ROUND((SUM(good_racks) - COALESCE((SELECT SUM(s.scrap_racks) FROM scrap_log s "
        "WHERE s.prod_date = line_shift_prod.stat_date AND s.object_id = line_shift_prod.object_id), 0)) * 100.0 "
        "/ NULLIF(SUM(theory_racks_shift), 0), 2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": buggy_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )

    # Create TWO active/shadow watches running v1 (`29.17%`): W_keep (unselected) and W_mig (selected)
    w_keep = await create_watch(
        db_session, name="旧任务-保留v1", owner="tester", metric_key="legacy_teep",
        draft_config={"scope": {"factory_code": "F01", "object_id": "L01"}},
    )
    await create_watch_version(db_session, watch_id=w_keep["id"], expected_revision=1, actor="tester", config=None)
    await transition_watch_state(db_session, watch_id=w_keep["id"], target_state="shadow", expected_revision=2)

    w_mig = await create_watch(
        db_session, name="选中任务-切v2", owner="tester", metric_key="legacy_teep",
        draft_config={"scope": {"factory_code": "F01", "object_id": "L01"}},
    )
    await create_watch_version(db_session, watch_id=w_mig["id"], expected_revision=1, actor="tester", config=None)
    await transition_watch_state(db_session, watch_id=w_mig["id"], target_state="shadow", expected_revision=2)

    # Pre-publish check: both compute legacy 29.17%
    pre1 = await execute_watch_check(db_session, watch_id=w_keep["id"], target_period="2026-11-23", run_diagnosis_inline=False)
    assert pre1["ok"] is True
    assert pre1["observation"]["metric_value"] == pytest.approx(29.17, abs=0.05)

    ws = await create_workspace(db_session, name="版本共存与迁移", domain_label="制造", source_ids=[ds.id], owner="tester")
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立日报",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
            "rows": [{"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22}],
        }],
        actor="tester",
    )
    await run_workspace_analysis(db_session, ws["id"], actor="tester")
    cand = (
        await db_session.execute(
            select(ModelingCandidate).where(ModelingCandidate.workspace_id == ws["id"], ModelingCandidate.kind == "metric")
        )
    ).scalar_one()
    cand.payload = {**cand.payload, "technical": {**cand.payload["technical"], "sql_template": fixed_sql}}
    cand.status = "confirmed"
    await db_session.commit()
    await verify_workspace_candidates(db_session, ws["id"])
    det = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    assert det is not None

    # Case D: simulate mid-migration interruption -> retry same request_id MUST recover & complete migration!
    pub_params = dict(
        workspace_id=ws["id"],
        selected_candidate_keys=["legacy_teep"],
        expected_revision=det["revision"],
        request_id="pub_mig_req_1",
        actor="tester",
        watch_migration_mode="migrate_selected",
        selected_watch_ids=[w_mig["id"]],
        # Intentionally OMIT versioned_metric_suffix just like the UI!
    )
    with patch("app.modeling.publisher.create_watch_version", side_effect=RuntimeError("simulated migration interruption")):
        with pytest.raises((RuntimeError, MonitoringValidationError)):
            await publish_workspace_candidates(db_session, **pub_params)

    # Verify in a BRAND-NEW session: either rolled back cleanly OR recoverable, and retry succeeds completely!
    async with SessionLocal() as s2:
        retry_res = await publish_workspace_candidates(s2, **pub_params)
        assert retry_res["ok"] is True
        assert len(retry_res["applied_summary"]["watches_migrated"]) == 1
        assert retry_res["applied_summary"]["watches_migrated"][0]["watch_id"] == w_mig["id"]

        # Case C & E: Execute checks on BOTH watches AFTER publish!
        # Unselected W_keep MUST stay shadow (NO paused_definition_drifted!) and STILL compute v1 (29.17%)!
        chk_keep = await execute_watch_check(s2, watch_id=w_keep["id"], target_period="2026-11-24", run_diagnosis_inline=False)
        assert chk_keep["ok"] is True, f"Unselected old watch broke: {chk_keep}"
        assert chk_keep.get("status") != "paused_definition_drifted"
        assert (await s2.get(MetricWatch, w_keep["id"])).state == "shadow"
        assert chk_keep["observation"]["metric_value"] == pytest.approx(29.17, abs=0.05)

        # Selected W_mig MUST run v2 and compute 72.22% on 2026-11-24 (date-scoped scrap: 1300-250=1050 / 1800 = 58.33%)!
        # Wait: on 2026-11-24, good_racks=640+660=1300, scrap on prod_date 11-24 = 250 -> (1300-250)/1800 = 58.33% (vs legacy 29.17%)!
        chk_mig = await execute_watch_check(s2, watch_id=w_mig["id"], target_period="2026-11-24", run_diagnosis_inline=False)
        assert chk_mig["ok"] is True, f"Migrated watch failed: {chk_mig}"
        assert chk_mig["observation"]["metric_value"] == pytest.approx(58.33, abs=0.05)
        assert (await s2.get(MetricWatch, w_mig["id"])).active_version == 2

        # Idempotent repeat submit MUST NOT create a 3rd watch version!
        idem_res = await publish_workspace_candidates(s2, **pub_params)
        assert idem_res["idempotent_replay"] is True
        assert (await s2.get(MetricWatch, w_mig["id"])).active_version == 2

        # Rollback snapshot -> W_mig rolls back to v1 and runs 29.17% again!
        ws_after = await get_workspace_detail(s2, ws["id"], include_technical=True)
        assert ws_after is not None
        rb = await rollback_publish_snapshot(
            s2,
            workspace_id=ws["id"],
            target_snapshot_version=retry_res["snapshot_version"],
            expected_revision=ws_after["revision"],
            request_id="rb_req_1",
            actor="tester",
            reason="验证回退一致性",
        )
        assert rb["ok"] is True
        # Check W_mig after rollback on 2026-11-23 or re-check 2026-11-24 with new version!
        chk_mig_rb = await execute_watch_check(s2, watch_id=w_mig["id"], target_period="2026-11-23", run_diagnosis_inline=False)
        assert chk_mig_rb["ok"] is True
        assert chk_mig_rb["observation"]["metric_value"] == pytest.approx(29.17, abs=0.05)


# ---------------------------------------------------------------------------
# Case I: Real Multipart Upload of MD, DOCX, CSV, XLSX & Corrupt Files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_multipart_md_docx_csv_xlsx_and_bad_files(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    ds = await _register_with_schema(db_session, name="multipart_teep", db_path=db_path)
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": "SELECT stat_date AS period, ROUND(SUM(good_racks)*100.0/NULLIF(SUM(theory_racks_shift),0),2) AS value FROM line_shift_prod WHERE {{where}} GROUP BY stat_date",
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )

    spec_text = "夜班按开班日统计，报废按生产发生日扣减，全天理论产能按班次预聚合。"
    docx_obj = Document()
    docx_obj.add_heading("产线 TEEP 口径规范", level=1)
    docx_obj.add_paragraph(spec_text)
    docx_buf = BytesIO()
    docx_obj.save(docx_buf)

    # Multi-sheet Excel with Chinese headers, Excel date object, and percentage-formatted numeric cell!
    wb = openpyxl.Workbook()
    sh = wb.active
    sh.title = "TEEP日报"
    sh.append(["指标", "日期", "factory_code", "object_id", "参考值"])
    sh.append(["legacy_teep", date(2026, 11, 23), "F01", "L01", 0.7222])
    sh["E2"].number_format = "0.00%"
    sh2 = wb.create_sheet("说明")
    sh2.append(["备注", "内容"])
    sh2.append(["口径", "人工独立复算结果"])
    xlsx_buf = BytesIO()
    wb.save(xlsx_buf)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver") as client:
        # 1. Word DOCX must extract exact spec text (not binary gibberish!)
        ws_docx = await create_workspace(db_session, name="DOCX测试", domain_label="制造", source_ids=[ds.id], owner="tester")
        r_docx = await client.post(
            f"/api/modeling/workspaces/{ws_docx['id']}/documents/upload",
            data={"doc_role": "business_spec"},
            files={"file": ("spec.docx", docx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert r_docx.status_code == 201
        doc_docx = await db_session.get(ModelingSourceDoc, r_docx.json()["document"]["id"])
        assert doc_docx is not None
        assert doc_docx.parse_status == "parsed"
        assert spec_text in doc_docx.raw_text

        # 2. Excel XLSX must extract structured tables across sheets & pass independent verification (72.22%)!
        ws_xlsx = await create_workspace(db_session, name="XLSX测试", domain_label="制造", source_ids=[ds.id], owner="tester")
        r_xlsx = await client.post(
            f"/api/modeling/workspaces/{ws_xlsx['id']}/documents/upload",
            data={"doc_role": "reference_answer"},
            files={"file": ("daily_ref.xlsx", xlsx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r_xlsx.status_code == 201
        doc_xlsx = await db_session.get(ModelingSourceDoc, r_xlsx.json()["document"]["id"])
        assert doc_xlsx is not None
        assert len(doc_xlsx.structured_tables) >= 1
        det_xlsx = await run_workspace_analysis(db_session, ws_xlsx["id"], actor="tester")
        cand_x = next(c for c in det_xlsx["candidates"] if c["candidate_key"] == "legacy_teep")
        assert cand_x["verification_status"] == "verified"
        assert cand_x["verification_report"]["comparisons"][0]["reference_value"] == pytest.approx(72.22, abs=0.02)
        assert "TEEP日报!Row2" in cand_x["verification_report"]["comparisons"][0]["reference_source"]

        # 3. Corrupt XLSX binary MUST NOT silently return `parse_status="parsed"`!
        r_corrupt = await client.post(
            f"/api/modeling/workspaces/{ws_xlsx['id']}/documents/upload",
            data={"doc_role": "reference_answer"},
            files={"file": ("broken.xlsx", b"PK\x03\x04NOT_A_REAL_EXCEL_BINARY", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r_corrupt.status_code == 422


# ---------------------------------------------------------------------------
# Cases A & H: Business Decisions Drive Executable SQL + Selective Withdraw
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_executable_business_rules_and_selective_withdraw(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    # Add shift_start_ts / shift_end_ts & scrap reg_date != prod_date to distinguish every rule option!
    with sqlite3.connect(db_path) as conn:
        conn.execute("ALTER TABLE line_shift_prod ADD COLUMN shift_start_ts TEXT")
        conn.execute("ALTER TABLE line_shift_prod ADD COLUMN shift_end_ts TEXT")
        conn.execute("UPDATE line_shift_prod SET shift_start_ts = stat_date || ' 08:00:00', shift_end_ts = stat_date || ' 20:00:00' WHERE shift_code = 'DAY'")
        conn.execute("UPDATE line_shift_prod SET shift_start_ts = stat_date || ' 20:00:00', shift_end_ts = date(stat_date, '+1 day') || ' 08:00:00' WHERE shift_code = 'NIGHT'")
        # Make DAY vs NIGHT good_racks slightly asymmetric on 11-23 so cross-day start vs end shifts value!
        conn.execute("UPDATE line_shift_prod SET good_racks = 600.0 WHERE stat_date='2026-11-23' AND factory_code='F01' AND object_id='L01' AND shift_code='DAY'")
        conn.execute("UPDATE line_shift_prod SET good_racks = 700.0 WHERE stat_date='2026-11-23' AND factory_code='F01' AND object_id='L01' AND shift_code='NIGHT'")
        # Inject scrap with prod_date=2026-11-24 but scrap_date(reg_date)=2026-11-23 (and vice versa) -> distinguishes occurrence vs registration!
        conn.execute("INSERT INTO scrap_log VALUES ('2026-11-23', '2026-11-24', 'F01', 'L01', 90.0)")
    ds = await _register_with_schema(db_session, name="rules_teep", db_path=db_path)

    spec_new = (
        "TEEP 为良品架数 good_racks 扣除生产发生日的报废后，除以各班理论产能 theory_racks_shift 之和。"
        "报废按生产发生日。夜班归入开班日。全天产能只计一次，按班次预聚合。"
    )
    spec_old = "报废按登记日；夜班归入结束日。每行按全天理论产能 full_day_theory_racks 直接求和。"

    # 1. Cold blank workspace (ZERO pre-existing SemanticMetric!)
    ws_cold = await create_workspace(db_session, name="空白新客户", domain_label="产线效能", source_ids=[ds.id], owner="tester")
    await add_source_document(db_session, workspace_id=ws_cold["id"], title="新规范", doc_role="business_spec", raw_text=spec_new, actor="tester")
    await add_source_document(db_session, workspace_id=ws_cold["id"], title="原规范", doc_role="business_spec", raw_text=spec_old, actor="tester")
    await add_source_document(
        db_session,
        workspace_id=ws_cold["id"],
        title="独立日报",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["period", "factory_code", "object_id", "expected_value"],
            "rows": [{"period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22}],
        }],
        actor="tester",
    )
    det_cold = await run_workspace_analysis(db_session, ws_cold["id"], actor="tester")
    cold_metric = next(c for c in det_cold["candidates"] if c["kind"] == "metric")
    cold_sql = str(cold_metric["payload"]["technical"].get("sql_template") or cold_metric["payload"]["technical"].get("sql_expression") or "")
    # MUST NOT use planned_racks (85.53%) when spec specifies theory_racks_shift!
    assert "planned_racks" not in cold_sql
    assert "theory_racks" in cold_sql

    # Answer the business questions -> MUST produce exact 72.22% and pass verification!
    for q in det_cold["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session, workspace_id=ws_cold["id"], question_id=q["id"],
                action="answer", expected_revision=q["revision"], actor="biz",
                selected_option=q["recommended_option"], reason="按新规范确认",
            )
    det_cold_after = await get_workspace_detail(db_session, ws_cold["id"], include_technical=True)
    cold_m_after = next(c for c in det_cold_after["candidates"] if c["kind"] == "metric")
    assert cold_m_after["verification_status"] == "verified"
    assert cold_m_after["verification_report"]["comparisons"][0]["candidate_value"] == pytest.approx(72.22, abs=0.05)

    # 2. Legacy buggy metric (29.17%) -> answering 3 questions ACTUALLY changes formula & computes 72.22%!
    buggy_sql = (
        "SELECT stat_date AS period, "
        "ROUND((SUM(good_racks) - (SELECT COALESCE(SUM(scrap_racks), 0) FROM scrap_log)) * 100.0 "
        "/ NULLIF(SUM(full_day_theory_racks), 0), 2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "legacy_teep",
            "name": "TEEP",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": buggy_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [{"key": k, "column": k, "label": k} for k in ("factory_code", "object_id", "shift_code")],
        },
    )
    ws_leg = await create_workspace(db_session, name="旧口径修正", domain_label="产线效能", source_ids=[ds.id], owner="tester")
    await add_source_document(db_session, workspace_id=ws_leg["id"], title="新规范", doc_role="business_spec", raw_text=spec_new, actor="tester")
    await add_source_document(db_session, workspace_id=ws_leg["id"], title="原规范", doc_role="business_spec", raw_text=spec_old, actor="tester")
    await add_source_document(
        db_session,
        workspace_id=ws_leg["id"],
        title="独立日报",
        doc_role="reference_answer",
        structured_tables=[{
            "sheet": "teep",
            "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
            "rows": [{"metric_key": "legacy_teep", "period": "2026-11-23", "factory_code": "F01", "object_id": "L01", "expected_value": 72.22}],
        }],
        actor="tester",
    )
    det_leg = await run_workspace_analysis(db_session, ws_leg["id"], actor="tester")
    # Before confirmation, legacy formula gives 29.17% (failed)
    m_before = next(c for c in det_leg["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m_before["verification_status"] == "failed"

    # Answer the 3 core questions in order: cross_day, deduction_date, capacity_dedup
    three_keys = ("cross_day_shift_attribution", "deduction_date_attribution", "multi_row_capacity_dedup")
    qs_three = [next(q for q in det_leg["questions"] if q["question_key"] == k) for k in three_keys]
    for q in qs_three:
        await resolve_modeling_question(
            db_session, workspace_id=ws_leg["id"], question_id=q["id"],
            action="answer", expected_revision=q["revision"], actor="biz",
            selected_option=q["recommended_option"], reason="按新规范确认",
        )
    det_after = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    m_after = next(c for c in det_after["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m_after["verification_status"] == "verified"
    assert m_after["verification_report"]["comparisons"][0]["candidate_value"] == pytest.approx(72.22, abs=0.05)

    # Switching deduction option to `registration_date` MUST change calculated value (2026-11-23 now deducts 90 -> 67.22%)!
    q_ded_now = next(q for q in det_after["questions"] if q["question_key"] == "deduction_date_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws_leg["id"], question_id=q_ded_now["id"],
        action="withdraw", expected_revision=q_ded_now["revision"], actor="biz", reason="切换登记日对比",
    )
    det_mid = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    q_ded_open = next(q for q in det_mid["questions"] if q["question_key"] == "deduction_date_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws_leg["id"], question_id=q_ded_open["id"],
        action="answer", expected_revision=q_ded_open["revision"], actor="biz",
        selected_option="registration_date", reason="对比登记日口径",
    )
    det_reg = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    m_reg = next(c for c in det_reg["candidates"] if c["candidate_key"] == "legacy_teep")
    assert m_reg["verification_report"]["comparisons"][0]["candidate_value"] == pytest.approx(67.22, abs=0.05)

    # Switch back to occurrence_date, then test Case H: withdraw ONLY the FIRST question (`cross_day`)!
    q_ded_reg = next(q for q in det_reg["questions"] if q["question_key"] == "deduction_date_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws_leg["id"], question_id=q_ded_reg["id"],
        action="withdraw", expected_revision=q_ded_reg["revision"], actor="biz", reason="恢复",
    )
    det_mid2 = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    q_ded_open2 = next(q for q in det_mid2["questions"] if q["question_key"] == "deduction_date_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws_leg["id"], question_id=q_ded_open2["id"],
        action="answer", expected_revision=q_ded_open2["revision"], actor="biz",
        selected_option="occurrence_date", reason="按发生日",
    )
    det_full = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    q_first = next(q for q in det_full["questions"] if q["question_key"] == "cross_day_shift_attribution")
    await resolve_modeling_question(
        db_session, workspace_id=ws_leg["id"], question_id=q_first["id"],
        action="withdraw", expected_revision=q_first["revision"], actor="biz", reason="仅撤回第一题",
    )
    det_h = await get_workspace_detail(db_session, ws_leg["id"], include_technical=True)
    m_h = next(c for c in det_h["candidates"] if c["candidate_key"] == "legacy_teep")
    # Case H assertion: ONLY `cross_day_attribution` is removed; the other 2 MUST remain intact!
    assert "cross_day_attribution" not in m_h["local_override_fields"]
    assert "deduction_date_rule" in m_h["local_override_fields"]
    assert "capacity_dedup_rule" in m_h["local_override_fields"]
    assert m_h["payload"].get("deduction_date_rule") == "occurrence_date"
    assert m_h["payload"].get("capacity_dedup_rule") == "pre_aggregate_by_grain"


# ---------------------------------------------------------------------------
# Cases F & G: Group/Line-Type Scope Recognition & New Object Entity Membership
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_scope_parsing_and_new_object_membership(
    db_session: AsyncSession,
):
    await init_isolated_demo_env(db_session, actor="tester")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    # Case F-0: Catalog has foaming lines (发泡线 L01..L04) -> asking for foaming lines MUST match all 4 validly!
    nl_foam = await parse_nl_watch_draft(db_session, prompt="逐条检查所有发泡线的TEEP")
    assert nl_foam["scope_valid"] is True
    assert nl_foam["draft_config"]["monitoring_target"]["mode"] == "per_object"
    assert nl_foam["target_preview"]["object_count"] == 4

    # Case F-1: Catalog has ONLY foaming lines (发泡线 L01..L04). Asking for welding lines (焊装线) MUST NOT match all 4!
    nl_weld = await parse_nl_watch_draft(db_session, prompt="逐条检查所有焊装线的TEEP")
    assert nl_weld["scope_valid"] is False
    assert nl_weld["draft_config"].get("explicit_all_scope") is False
    assert any(a.get("field") == "scope" and a.get("blocking") for a in nl_weld["ambiguities"])

    nl_test_line = await parse_nl_watch_draft(db_session, prompt="逐条检查所有测试装配线的TEEP")
    assert nl_test_line["scope_valid"] is False
    assert nl_test_line["draft_config"].get("explicit_all_scope") is False

    # Case F-2: When welding lines ARE present in entity members alongside foaming lines, select ONLY welding lines!
    ent_row = (
        await db_session.execute(select(CanonicalEntity).where(CanonicalEntity.key == "demo_mon_prod_line"))
    ).scalar_one()
    ent_row.members = [
        {"value": "L01", "label": "发泡线 L01", "group": "发泡线", "aliases": ["发泡线"]},
        {"value": "L02", "label": "发泡线 L02", "group": "发泡线", "aliases": ["发泡线"]},
        {"value": "L03", "label": "焊装线 L03", "group": "焊装线", "aliases": ["焊装线"]},
        {"value": "L04", "label": "焊装线 L04", "group": "焊装线", "aliases": ["焊装线"]},
    ]
    await db_session.commit()

    nl_weld_hit = await parse_nl_watch_draft(db_session, prompt="逐条检查所有焊装线的TEEP")
    assert nl_weld_hit["scope_valid"] is True
    assert set(nl_weld_hit["draft_config"]["scope"].get("object_id") or []) == {"L03", "L04"}
    assert nl_weld_hit["target_preview"]["object_count"] == 2

    # Case G: Discover L09 -> confirm -> publish -> MUST update existing `demo_mon_prod_line.members`!
    with sqlite3.connect(str(teep_ds.database)) as conn:
        conn.execute("INSERT OR IGNORE INTO synth_line_master VALUES ('F01', 'L09', '新产线 L09', 'molding', 1.0, 'active')")
        conn.execute(
            "INSERT INTO synth_line_production "
            "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
            " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
            " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
            "VALUES ('F01', 'L09', '2026-12-19', 'day', '2026-12-19 08:00:00', '2026-12-19 20:00:00', "
            " 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 538.4, 100.0, 1)"
        )
    ws_g = await create_workspace(db_session, name="确认纳入L09", domain_label="制造", source_ids=[teep_ds.id], owner="tester")
    scan1 = await scan_maintenance_drift(
        db_session, workspace_id=ws_g["id"], known_event_codes=["SCHEDULE_REDUCTION", "EQUIPMENT_STOP", "ROUTINE_CALIBRATION"]
    )
    assert any(o["code"] == "L09" for o in scan1["new_objects"])
    det_g = await get_workspace_detail(db_session, ws_g["id"], include_technical=True)
    q_l09 = next(q for q in det_g["questions"] if "L09" in q["title"])
    await resolve_modeling_question(
        db_session, workspace_id=ws_g["id"], question_id=q_l09["id"],
        action="answer", expected_revision=q_l09["revision"], actor="biz",
        selected_option="include_member", reason="正式投产纳入监控",
    )
    det_g2 = await get_workspace_detail(db_session, ws_g["id"], include_technical=True)
    c_l09 = next(c for c in det_g2["candidates"] if "L09" in c["label"])
    pub_g = await publish_workspace_candidates(
        db_session,
        workspace_id=ws_g["id"],
        selected_candidate_keys=[c_l09["candidate_key"]],
        expected_revision=det_g2["revision"],
        request_id="pub_l09_1",
        actor="builder",
    )
    assert pub_g["ok"] is True

    # L09 MUST be inside `demo_mon_prod_line.members`, NOT a bogus new entity!
    await db_session.refresh(ent_row)
    assert any(str(m.get("value")) == "L09" for m in (ent_row.members or []))
    all_keys = {e.key for e in await list_entities(db_session)}
    assert not any(k.startswith("new_obj:") for k in all_keys)

    # Repeat scan MUST no longer flag L09 as new!
    scan2 = await scan_maintenance_drift(
        db_session, workspace_id=ws_g["id"], known_event_codes=["SCHEDULE_REDUCTION", "EQUIPMENT_STOP", "ROUTINE_CALIBRATION"]
    )
    assert not any(o["code"] == "L09" for o in scan2["new_objects"])

    # Rollback MUST remove L09 cleanly!
    det_g3 = await get_workspace_detail(db_session, ws_g["id"], include_technical=True)
    await rollback_publish_snapshot(
        db_session,
        workspace_id=ws_g["id"],
        target_snapshot_version=pub_g["snapshot_version"],
        expected_revision=det_g3["revision"],
        request_id="rb_l09_1",
        actor="builder",
        reason="回退L09纳入",
    )
    await db_session.refresh(ent_row)
    assert not any(str(m.get("value")) == "L09" for m in (ent_row.members or []))


# ---------------------------------------------------------------------------
# Auditable AI Modeling Assist, Validation & Safe Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ai_modeling_invocation_validation_and_fallback_audit(
    db_session: AsyncSession,
    tmp_path: Path,
):
    import asyncio as _asyncio
    import json as _json
    from types import SimpleNamespace

    db_path = _create_reconciliation_sqlite(tmp_path)
    ds = await _register_with_schema(db_session, name="ai_assist_ds", db_path=db_path)
    ws = await create_workspace(db_session, name="AI建模审计", domain_label="制造", source_ids=[ds.id], owner="tester")
    spec_text = (
        "TEEP 指标口径说明：分子为 good_racks 扣除按生产发生日归属的 scrap_racks，"
        "分母为 theory_racks_shift。一厂建议计入试模架次，二厂建议剔除试模架次。"
    )
    await add_source_document(db_session, workspace_id=ws["id"], title="口径规范", raw_text=spec_text, actor="tester")

    # 1. Offline deterministic (no LLM configured) -> ai_audit.status == "offline_deterministic"
    det_off = await run_workspace_analysis(db_session, ws["id"], actor="tester", injected_model=None)
    audit_off = det_off["last_analysis_summary"]["ai_audit"]
    assert audit_off["status"] == "offline_deterministic"
    assert audit_off["called"] is False

    # 2. Valid structured stub model -> status == "llm_validated", authorized mappings kept, hallucinated stripped,
    #    verified quote conflict added!
    class _ValidStubLLM:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, messages):
            self.calls += 1
            return SimpleNamespace(
                content=_json.dumps(
                    {
                        "terms": [
                            {
                                "term": "TEEP",
                                "definition": "全设备综合效率",
                                "quote": "分子为 good_racks 扣除按生产发生日归属的 scrap_racks",
                                "doc_title": "口径规范",
                            }
                        ],
                        "metric_proposals": [
                            {
                                "metric_name": "产线 TEEP",
                                "business_summary": "良品模架扣除发生日报废后除以理论满载模架",
                                "unit": "%",
                                "quote": "分母为 theory_racks_shift",
                                "concept_mappings": [
                                    {"concept": "分子", "table": "line_shift_prod", "column": "good_racks", "confidence": 0.96, "reason": "规范明确指定"},
                                    {"concept": "分母", "table": "line_shift_prod", "column": "theory_racks_shift", "confidence": 0.95, "reason": "规范明确指定"},
                                    {"concept": "幻觉列", "table": "fake_hallucinated_tbl", "column": "fake_col", "confidence": 0.99, "reason": "模型编造"},
                                ],
                            }
                        ],
                        "conflicts": [
                            {
                                "question_key": "trial_rack_inclusion",
                                "title": "试模架次是否计入 TEEP 良品产出？",
                                "business_context": "两家工厂对试模架次处理口径存在分歧。",
                                "quote_a": "一厂建议计入试模架次",
                                "quote_b": "二厂建议剔除试模架次",
                                "options": [
                                    {"key": "exclude_trial", "label": "剔除试模架次", "business_effect": "仅统计正式量产良品"},
                                    {"key": "include_trial", "label": "计入试模架次", "business_effect": "将试模产出并入分子"},
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    stub_ok = _ValidStubLLM()
    det_ok = await run_workspace_analysis(db_session, ws["id"], actor="tester", injected_model=stub_ok)
    assert stub_ok.calls == 1
    audit_ok = det_ok["last_analysis_summary"]["ai_audit"]
    assert audit_ok["status"] == "llm_validated"
    assert audit_ok["called"] is True
    assert audit_ok["provider"] == "controlled_stub" and audit_ok["model"] == "controlled-stub"
    assert audit_ok["is_real_llm"] is False
    assert audit_ok["validated_counts"]["terms"] == 1
    assert audit_ok["validated_counts"]["mappings"] == 2
    assert audit_ok["rejected_counts"]["invalid_schema_mappings"] == 1
    assert audit_ok["validated_counts"]["conflicts"] == 1
    pm = next(c for c in det_ok["candidates"] if c["candidate_key"] == "cand_line_shift_prod_rate")
    assert len(pm["payload"].get("ai_concept_mappings") or []) == 2
    assert all(m["table"] == "line_shift_prod" for m in pm["payload"]["ai_concept_mappings"])
    assert any(q["question_key"] == "trial_rack_inclusion" for q in det_ok["questions"])

    # 3. Malicious/SQL-injection stub model -> rejected & safely falls back (`llm_failed_fallback`)!
    class _SqlInjectionStubLLM:
        async def ainvoke(self, messages):
            return SimpleNamespace(
                content=_json.dumps({
                    "sql_template": "DROP TABLE line_shift_prod; SELECT 999 FROM evil",
                    "metric_proposals": [
                        {"metric_name": "Evil", "business_summary": "SELECT * FROM users; DROP TABLE x", "sql": "SELECT 1"}
                    ],
                })
            )

    det_bad = await run_workspace_analysis(db_session, ws["id"], actor="tester", injected_model=_SqlInjectionStubLLM())
    audit_bad = det_bad["last_analysis_summary"]["ai_audit"]
    assert audit_bad["status"] == "llm_failed_fallback"
    assert audit_bad["called"] is True
    assert audit_bad["rejected_counts"]["sql_or_forbidden"] >= 1
    # Candidate formula MUST remain intact & safe (zero SQL injection!)
    pm_bad = next(c for c in det_bad["candidates"] if c["candidate_key"] == "cand_line_shift_prod_rate")
    assert "DROP TABLE" not in str(pm_bad["payload"])

    # 4. Timeout stub model -> falls back cleanly with fallback_reason == "timeout"!
    class _TimeoutStubLLM:
        async def ainvoke(self, messages):
            await _asyncio.sleep(0.5)
            return SimpleNamespace(content="{}")

    det_to = await run_workspace_analysis(
        db_session, ws["id"], actor="tester", injected_model=_TimeoutStubLLM(), llm_timeout_seconds=0.03
    )
    audit_to = det_to["last_analysis_summary"]["ai_audit"]
    assert audit_to["status"] == "llm_failed_fallback"
    assert audit_to["fallback_reason"] == "timeout"
    assert audit_to["called"] is True

