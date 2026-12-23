"""Self-Service First-Time Onboarding & Blank-Workspace Productization Tests.

Covers:
1. 5-stage read-only datasource preflight (driver / config / connectivity / readonly_permission /
   schema_preview) and deterministic error classification via local & mocked faults
   (NEVER contacts real Oracle/VPN/customer systems).
2. Downloadable pure synthetic sample packs & blank-input guide with zero DB side effects and
   blank formal workspace default (zero auto-injected demo business objects).
3. Blank-workspace Manufacturing TEEP E2E via HTTP APIs (Excel upload -> multi-doc upload ->
   deliberate wrong rule choice -> reconciliation failure & publish block -> withdraw mistake ->
   confirm right rules + business calendar/timezone/shift -> save & exit checkpoint + reload ->
   retry verification 5/5 pass -> preview & publish -> post-publish doc upload impact summary).
4. Blank-workspace Logistics Order SLA E2E with 100% renamed/anonymized columns via HTTP APIs
   (Excel upload -> DOCX + XLSX ref -> builder dropdown field/composite/event mapping ->
   business calendar/event-window -> 5/5 verification pass -> publish & verify composite entity).
5. Role permission boundaries (`business_user` vs `builder`) and formal/rehearsal isolation.
"""
from __future__ import annotations

import importlib.util
from io import BytesIO
from pathlib import Path
import sqlite3
from typing import Any

from docx import Document as DocxDocument
from httpx import ASGITransport, AsyncClient
import openpyxl
import pytest
from sqlalchemy import select

from app.api import deps
from app.core.config import settings
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingWorkspace
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from tests.appdb import isolated_sqlite_app_db


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.fixture
async def iso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Per-test isolated SQLite app DB + isolated upload/raw storage directory."""
    data_dir = tmp_path / "data_store"
    (data_dir / "uploads").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "data_dir", data_dir)
    monkeypatch.setenv("AGENTLAB_DISABLE_DOTENV", "1")
    async with isolated_sqlite_app_db(tmp_path) as session:
        async with AsyncClient(
            transport=ASGITransport(app=fastapi_app),
            base_url="http://test",
        ) as client:
            yield session, client, tmp_path


def _make_sqlite_db(path: Path, with_tables: bool = True) -> None:
    conn = sqlite3.connect(str(path))
    try:
        if with_tables:
            conn.execute("CREATE TABLE demo_metrics (dt TEXT, val REAL)")
            conn.execute("INSERT INTO demo_metrics VALUES ('2026-11-30', 72.22)")
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. 5-Stage Read-Only Datasource Preflight & Error Classification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_datasource_preflight_5_stages_and_error_classification(
    iso_env,
    monkeypatch: pytest.MonkeyPatch,
):
    _, client, tmp_path = iso_env

    # 1a. Valid local SQLite DB -> 5/5 stages passed
    good_db = tmp_path / "valid_ro.db"
    _make_sqlite_db(good_db, with_tables=True)
    res_ok = await client.post(
        "/api/datasources/preflight",
        json={
            "name": "valid_local",
            "kind": "sqlite",
            "database": str(good_db),
            "readonly": True,
        },
    )
    assert res_ok.status_code == 200, res_ok.text
    body = res_ok.json()
    assert body["ok"] is True
    assert body["error_category"] == "none"
    assert [c["key"] for c in body["checks"]] == [
        "driver",
        "config",
        "connectivity",
        "readonly_permission",
        "schema_preview",
    ]
    assert all(c["status"] == "passed" for c in body["checks"])
    assert body["table_count"] == 1
    assert "demo_metrics" in body["sample_tables"]

    # 1b. Missing SQLite file -> file_missing
    res_missing = await client.post(
        "/api/datasources/preflight",
        json={"kind": "sqlite", "database": str(tmp_path / "does_not_exist.db")},
    )
    assert res_missing.status_code == 200
    assert res_missing.json()["ok"] is False
    assert res_missing.json()["error_category"] == "file_missing"
    assert res_missing.json()["checks"][1]["fix_hint"]

    # 1c. Corrupt non-database file -> not_a_database
    bad_file = tmp_path / "not_a_db.db"
    bad_file.write_text("this is plain text not sqlite", encoding="utf-8")
    res_bad = await client.post(
        "/api/datasources/preflight",
        json={"kind": "sqlite", "database": str(bad_file)},
    )
    assert res_bad.status_code == 200
    assert res_bad.json()["ok"] is False
    assert res_bad.json()["error_category"] == "not_a_database"

    # 1d. Empty SQLite DB (0 tables) -> schema_empty
    empty_db = tmp_path / "empty.db"
    _make_sqlite_db(empty_db, with_tables=False)
    res_empty = await client.post(
        "/api/datasources/preflight",
        json={"kind": "sqlite", "database": str(empty_db)},
    )
    assert res_empty.status_code == 200
    empty_body = res_empty.json()
    assert empty_body["ok"] is False
    assert empty_body["error_category"] == "schema_empty"
    assert empty_body["checks"][-1]["key"] == "schema_preview"
    assert empty_body["checks"][-1]["status"] == "failed"

    # 1e. Reserved application DB path -> reserved_path
    res_reserved = await client.post(
        "/api/datasources/preflight",
        json={"kind": "sqlite", "database": str(settings.db_path)},
    )
    assert res_reserved.status_code == 200
    assert res_reserved.json()["ok"] is False
    assert res_reserved.json()["error_category"] == "reserved_path"

    # 1f. Unsupported connector kind -> unsupported_kind
    res_unsup = await client.post(
        "/api/datasources/preflight",
        json={"kind": "snowflake_unsupported", "database": "db1"},
    )
    assert res_unsup.status_code == 200
    assert res_unsup.json()["ok"] is False
    assert res_unsup.json()["error_category"] == "unsupported_kind"

    # 1g. Mocked missing Oracle driver -> driver_missing
    real_find_spec = importlib.util.find_spec

    def _missing_oracle_spec(name: str, *args: Any, **kwargs: Any):
        if name == "oracledb":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", _missing_oracle_spec)
    res_drv = await client.post(
        "/api/datasources/preflight",
        json={
            "kind": "oracle",
            "host": "127.0.0.1",
            "port": 1521,
            "database": "ORCLPDB1",
            "username": "ro_user",
            "password": "SUPER_SECRET_PASSWORD_999",
        },
    )
    assert res_drv.status_code == 200
    assert res_drv.json()["ok"] is False
    assert res_drv.json()["error_category"] == "driver_missing"
    assert "SUPER_SECRET_PASSWORD_999" not in res_drv.text

    # 1h. Mocked Oracle driver present, missing service_name -> invalid_config
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: object())
    res_cfg = await client.post(
        "/api/datasources/preflight",
        json={"kind": "oracle", "host": "127.0.0.1", "database": ""},
    )
    assert res_cfg.status_code == 200
    assert res_cfg.json()["ok"] is False
    assert res_cfg.json()["error_category"] == "invalid_config"

    # 1i. Mocked ORA-01017 auth failure -> auth_failed (secret never leaked)
    from app.api import datasources as ds_api

    async def _fail_auth(_ds: Any, *, cached: bool = False):
        return {
            "ok": False,
            "error": "账号或密码认证失败",
            "hint": "请核对只读账号与密码",
            "detail": "DPY-6005: ORA-01017: invalid username/password; logon denied",
            "elapsed_ms": 12,
        }

    monkeypatch.setattr(ds_api, "_probe", _fail_auth)
    res_auth = await client.post(
        "/api/datasources/preflight",
        json={
            "kind": "oracle",
            "host": "127.0.0.1",
            "port": 1521,
            "database": "ORCLPDB1",
            "username": "ro_user",
            "password": "TOP_SECRET_CRED_888",
        },
    )
    assert res_auth.status_code == 200
    assert res_auth.json()["ok"] is False
    assert res_auth.json()["error_category"] == "auth_failed"
    assert "TOP_SECRET_CRED_888" not in res_auth.text

    # 1j. Mocked ORA-01031 permission denied -> permission_denied
    async def _fail_perm(_ds: Any, *, cached: bool = False):
        return {
            "ok": False,
            "error": "只读权限不足",
            "hint": "请联系 DBA 授予 SELECT 权限",
            "detail": "ORA-01031: insufficient privileges",
            "elapsed_ms": 15,
        }

    monkeypatch.setattr(ds_api, "_probe", _fail_perm)
    res_perm = await client.post(
        "/api/datasources/preflight",
        json={
            "kind": "oracle",
            "host": "127.0.0.1",
            "port": 1521,
            "database": "ORCLPDB1",
            "username": "ro_user",
        },
    )
    assert res_perm.status_code == 200
    assert res_perm.json()["ok"] is False
    assert res_perm.json()["error_category"] == "permission_denied"

    # 1k. Mocked network timeout -> timeout
    async def _fail_timeout(_ds: Any, *, cached: bool = False):
        return {
            "ok": False,
            "error": "连接超时",
            "hint": "请检查网络策略与防火墙",
            "detail": "connection timed out after 5s",
            "elapsed_ms": 5000,
        }

    monkeypatch.setattr(ds_api, "_probe", _fail_timeout)
    res_to = await client.post(
        "/api/datasources/preflight",
        json={
            "kind": "postgresql",
            "host": "127.0.0.1",
            "port": 5432,
            "database": "analytics",
            "username": "ro_user",
        },
    )
    assert res_to.status_code == 200
    assert res_to.json()["ok"] is False
    assert res_to.json()["error_category"] == "timeout"

    # 1l. Saved datasource preflight route persists check status
    monkeypatch.undo()
    monkeypatch.setattr(settings, "data_dir", tmp_path / "data_store")
    created = await client.post(
        "/api/datasources",
        json={"name": "saved_local_ro", "kind": "sqlite", "database": str(good_db), "readonly": True},
    )
    assert created.status_code == 201, created.text
    ds_id = created.json()["id"]
    res_saved = await client.post(f"/api/datasources/{ds_id}/preflight")
    assert res_saved.status_code == 200, res_saved.text
    assert res_saved.json()["ok"] is True
    assert res_saved.json()["table_count"] == 1


# ---------------------------------------------------------------------------
# 2. Pure Synthetic Sample Packs & Blank Workspace Isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_sample_packs_and_blank_input_guide_isolated(iso_env):
    session, client, _ = iso_env

    # Blank environment starts with ZERO pre-injected workspaces/datasources/metrics
    ws_list = await client.get("/api/modeling/workspaces")
    assert ws_list.status_code == 200
    assert ws_list.json()["items"] == []

    # List sample packs
    samples_res = await client.get("/api/modeling/samples")
    assert samples_res.status_code == 200
    packs = samples_res.json()["packs"]
    pack_ids = {p["pack_id"] for p in packs}
    assert pack_ids == {"mfg_teep_pack", "logistics_sla_renamed_pack", "blank_input_guide"}
    assert all(p["is_synthetic"] is True for p in packs)
    log_pack = next(p for p in packs if p["pack_id"] == "logistics_sla_renamed_pack")
    assert log_pack["renamed_schema"] is True

    # Download and parse every single sample file
    for p in packs:
        for f in p["files"]:
            dl = await client.get(f["download_url"])
            assert dl.status_code == 200, f"failed download {f['download_url']}"
            assert len(dl.content) > 50
            fname = f["filename"].lower()
            if fname.endswith(".xlsx"):
                wb = openpyxl.load_workbook(BytesIO(dl.content), read_only=True)
                assert len(wb.sheetnames) >= 1
                wb.close()
            elif fname.endswith(".docx"):
                doc = DocxDocument(BytesIO(dl.content))
                full_text = "\n".join(par.text for par in doc.paragraphs)
                assert "纯合成演练样例" in full_text
            elif fname.endswith(".md"):
                txt = dl.content.decode("utf-8")
                assert len(txt) > 100

    # Zero side effects on blank DB
    assert (await session.execute(select(ModelingWorkspace))).scalars().all() == []
    assert (await session.execute(select(DataSource))).scalars().all() == []
    assert (await session.execute(select(SemanticMetric))).scalars().all() == []


# ---------------------------------------------------------------------------
# 3. Blank-Workspace Manufacturing TEEP E2E (Excel -> Conflict -> Mistake ->
#    Withdraw -> Calendar -> Save/Exit -> Retry -> Publish -> Doc Change Impact)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_blank_workspace_mfg_teep_e2e_mistake_recovery_and_doc_impact(iso_env):
    _, client, _ = iso_env

    # Fetch pure synthetic sample bytes via API
    data_bytes = (await client.get("/api/modeling/samples/mfg_teep_pack/download/data_xlsx")).content
    spec_bytes = (await client.get("/api/modeling/samples/mfg_teep_pack/download/spec_docx")).content
    conflict_bytes = (await client.get("/api/modeling/samples/mfg_teep_pack/download/conflict_md")).content
    ref_bytes = (await client.get("/api/modeling/samples/mfg_teep_pack/download/reference_xlsx")).content

    # Step 1: Create blank formal workspace
    ws_res = await client.post(
        "/api/modeling/workspaces",
        json={
            "name": "制造发泡线 TEEP 空白建模",
            "domain_label": "离散制造",
            "description": "空白空间端到端自测",
            "source_ids": [],
        },
    )
    assert ws_res.status_code == 201, ws_res.text
    ws_id = ws_res.json()["id"]

    # Initial onboarding state must report clear blockers with fix actions
    init_detail = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    init_blocker_codes = {b["code"] for b in init_detail["onboarding_state"]["blockers"]}
    assert "no_datasource_linked" in init_blocker_codes
    assert "no_documents_uploaded" in init_blocker_codes
    assert all(b["reason"] and b["fix_action"] for b in init_detail["onboarding_state"]["blockers"])

    # Step 2: Import multi-sheet Excel directly as read-only SQLite datasource (ZERO SQL)
    up_ds = await client.post(
        "/api/datasources/upload",
        files={"file": ("mfg_teep_synthetic_data.xlsx", data_bytes, XLSX_MIME)},
        data={"name": "mfg_teep_trial", "description": "合成制造多表数据"},
    )
    assert up_ds.status_code == 201, up_ds.text
    ds_id = up_ds.json()["source"]["id"]
    assert len(up_ds.json()["tables"]) == 4

    # Attach datasource to workspace via PATCH
    patch_ds = await client.patch(
        f"/api/modeling/workspaces/{ws_id}",
        json={"source_ids": [ds_id]},
    )
    assert patch_ds.status_code == 200, patch_ds.text
    ob_after_ds = patch_ds.json()["onboarding_state"]
    assert len(ob_after_ds["linked_sources"]) == 1
    assert ob_after_ds["linked_sources"][0]["table_count"] == 4
    assert "mfg_shift_prod" in ob_after_ds["available_schema_tables"]

    # Step 3: Upload Word spec + conflicting finance memo + multi-line Excel reference
    for fname, raw, mime, role, title in [
        ("mfg_teep_spec_v1.docx", spec_bytes, DOCX_MIME, "business_spec", "生产部 TEEP 规范 v1"),
        ("mfg_teep_legacy_conflict.md", conflict_bytes, "text/markdown", "supplement", "财务旧口径冲突备忘"),
        ("mfg_teep_reference_answers.xlsx", ref_bytes, XLSX_MIME, "reference_answer", "独立多线 TEEP 核对表"),
    ]:
        r = await client.post(
            f"/api/modeling/workspaces/{ws_id}/documents/upload",
            files={"file": (fname, raw, mime)},
            data={"title": title, "doc_role": role, "version_label": "v1"},
        )
        assert r.status_code == 201, f"doc upload failed for {fname}: {r.text}"

    # Step 4: Joint AI + schema analysis
    an_res = await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")
    assert an_res.status_code == 200, an_res.text
    an_body = an_res.json()
    assert an_body["open_question_count"] >= 3
    q_by_key = {q["question_key"]: q for q in an_body["questions"]}
    assert "cross_day_shift_attribution" in q_by_key
    assert "deduction_date_attribution" in q_by_key
    assert "multi_row_capacity_dedup" in q_by_key

    # Step 5 (Negative / Mistake Recovery): Deliberately select WRONG shift rule (`shift_end_date`, per legacy memo)
    q_shift = q_by_key["cross_day_shift_attribution"]
    r_wrong = await client.post(
        f"/api/modeling/workspaces/{ws_id}/questions/{q_shift['id']}/resolve",
        json={
            "expected_revision": q_shift["revision"],
            "action": "answer",
            "selected_option": "shift_end_date",
            "reason": "模拟误选财务旧稿交班次日口径",
        },
    )
    assert r_wrong.status_code == 200, r_wrong.text

    # Confirm the other questions cleanly so only the wrong cross-day rule breaks reconciliation
    refreshed = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    for q in refreshed["questions"]:
        if q["status"] != "open":
            continue
        opt = (
            "strict_same_period_only"
            if q["question_key"] == "event_window_and_verification_boundary"
            else (q.get("recommended_option") or (q["options"][0]["key"] if q["options"] else None))
        )
        rr = await client.post(
            f"/api/modeling/workspaces/{ws_id}/questions/{q['id']}/resolve",
            json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
        )
        assert rr.status_code == 200, rr.text

    # Reconcile with wrong rule -> MUST fail and block publish!
    v_fail = await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})
    assert v_fail.status_code == 200, v_fail.text
    detail_fail = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    primary_fail = next(c for c in detail_fail["candidates"] if c["kind"] == "metric" and "prod" in c["candidate_key"])
    assert primary_fail["verification_status"] == "failed"
    fail_blockers = {b["code"]: b for b in detail_fail["onboarding_state"]["blockers"]}
    assert "reconciliation_failed" in fail_blockers
    assert fail_blockers["reconciliation_failed"]["can_retry"] is True

    # Step 6: Withdraw the mistaken answer, re-confirm right option (`shift_start_date`)
    q_shift_now = next(q for q in detail_fail["questions"] if q["question_key"] == "cross_day_shift_attribution")
    r_wd = await client.post(
        f"/api/modeling/workspaces/{ws_id}/questions/{q_shift_now['id']}/resolve",
        json={"expected_revision": q_shift_now["revision"], "action": "withdraw", "reason": "发现对账超差撤回误选"},
    )
    assert r_wd.status_code == 200, r_wd.text
    detail_wd = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    q_shift_open = next(q for q in detail_wd["questions"] if q["question_key"] == "cross_day_shift_attribution")
    assert q_shift_open["status"] == "open"

    r_fix = await client.post(
        f"/api/modeling/workspaces/{ws_id}/questions/{q_shift_open['id']}/resolve",
        json={
            "expected_revision": q_shift_open["revision"],
            "action": "answer",
            "selected_option": "shift_start_date",
            "reason": "改按生产部口径归入开班日",
        },
    )
    assert r_fix.status_code == 200, r_fix.text

    # Step 7: Configure business timezone, calendar, shift cutoff, event window & Save & Exit checkpoint
    patch_cal = await client.patch(
        f"/api/modeling/workspaces/{ws_id}",
        json={
            "business_settings": {
                "timezone": "Asia/Shanghai",
                "calendar_ref": "factory_2shift",
                "shift_mode": "two_shift",
                "business_day_cutoff_hour": 8,
                "non_working_days": ["Sun"],
                "event_window_lag_periods": 0,
            },
            "draft_checkpoint": {
                "last_active_tab": "verify",
                "draft_note": "已纠正产能去重规则，待执行对账与发布",
            },
        },
    )
    assert patch_cal.status_code == 200, patch_cal.text
    reloaded = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    assert reloaded["onboarding_state"]["business_settings"]["calendar_ref"] == "factory_2shift"
    assert reloaded["onboarding_state"]["business_settings"]["business_day_cutoff_hour"] == 8
    assert reloaded["onboarding_state"]["draft_checkpoint"]["last_active_tab"] == "verify"
    assert "纠正产能去重" in reloaded["onboarding_state"]["draft_checkpoint"]["draft_note"]

    # Step 8: Retry verification -> MUST pass 5/5 independent multi-line reference rows!
    v_ok = await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})
    assert v_ok.status_code == 200, v_ok.text
    detail_ok = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    primary_ok = next(c for c in detail_ok["candidates"] if c["kind"] == "metric" and "prod" in c["candidate_key"])
    assert primary_ok["verification_status"] == "verified", primary_ok["verification_report"]
    assert primary_ok["verification_report"]["coverage"]["verified_count"] == 5
    assert primary_ok["verification_report"]["coverage"]["required_count"] == 5
    assert detail_ok["onboarding_state"]["blockers"] == []

    # Step 9: Preview impact & Atomic Publish
    publish_keys = [
        c["candidate_key"]
        for c in detail_ok["candidates"]
        if c["status"] != "rejected" and not c["blocks_formal_alert"]
    ]
    imp = await client.post(
        f"/api/modeling/workspaces/{ws_id}/impact-preview",
        json={"selected_candidate_keys": publish_keys},
    )
    assert imp.status_code == 200, imp.text
    assert imp.json()["can_publish"] is True

    pub = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={
            "expected_revision": detail_ok["revision"],
            "selected_candidate_keys": publish_keys,
            "request_id": f"pub_mfg_{ws_id}",
            "watch_migration_mode": "keep_old_pinned",
            "reason": "空白空间 TEEP 验收发布",
        },
    )
    assert pub.status_code == 200, pub.text
    assert pub.json()["snapshot_version"] == 1

    # Create a shadow watch draft so doc-change impact detects affected watches too
    watch_res = await client.post(
        f"/api/modeling/workspaces/{ws_id}/watch-draft",
        json={
            "candidate_key": primary_ok["candidate_key"],
            "name": "发泡线 TEEP 逐线观察",
            "scope": {},
            "explicit_all_scope": True,
            "monitoring_target": {"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True},
        },
    )
    assert watch_res.status_code == 201, watch_res.text

    # Step 10: Upload a revised document -> verify clear change-impact explanation (metrics, watches, sealed history)
    doc_chg = await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents",
        json={
            "title": "生产部 TEEP 补充说明 v1.1",
            "doc_role": "supplement",
            "version_label": "v1.1",
            "raw_text": "补充说明：计划换型超过 30 分钟需单独备注，不影响已封存历史日报。",
        },
    )
    assert doc_chg.status_code == 201, doc_chg.text
    chg_impact = doc_chg.json()["change_impact"]
    assert chg_impact["has_existing_model"] is True
    assert len(chg_impact["affected_candidates"]) >= 1
    assert len(chg_impact["affected_watches"]) >= 1
    assert "不可变" in chg_impact["historical_results"]["sealed_reports_note"] or "封存" in chg_impact["historical_results"]["sealed_reports_note"]

    # Impact persists on workspace detail refresh
    after_chg = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    assert after_chg["onboarding_state"]["last_document_change_impact"]["changed_doc_title"] == "生产部 TEEP 补充说明 v1.1"


# ---------------------------------------------------------------------------
# 4. Blank-Workspace Logistics SLA E2E with 100% Renamed/Anonymized Columns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_blank_workspace_logistics_sla_100pct_renamed_columns(iso_env):
    session, client, _ = iso_env

    data_bytes = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec_bytes = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref_bytes = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content

    # Upload renamed Excel workbook (tables: ops_daily_fact, ops_incident_log)
    up_ds = await client.post(
        "/api/datasources/upload",
        files={"file": ("logistics_sla_renamed_data.xlsx", data_bytes, XLSX_MIME)},
        data={"name": "logistics_renamed_ro", "description": "匿名字段物流合成数据"},
    )
    assert up_ds.status_code == 201, up_ds.text
    ds_id = up_ds.json()["source"]["id"]

    # Create blank formal workspace and attach datasource
    ws = await client.post(
        "/api/modeling/workspaces",
        json={
            "name": "供应链仓配履约率（匿名字段）",
            "domain_label": "供应链物流",
            "source_ids": [ds_id],
        },
    )
    assert ws.status_code == 201, ws.text
    ws_id = ws.json()["id"]

    # Upload Word spec and Excel multi-depot reference report
    for fname, raw, mime, role, title in [
        ("logistics_sla_spec_v1.docx", spec_bytes, DOCX_MIME, "business_spec", "仓配履约率规范 v1"),
        ("logistics_sla_reference_answers.xlsx", ref_bytes, XLSX_MIME, "reference_answer", "独立多仓核对表"),
    ]:
        r = await client.post(
            f"/api/modeling/workspaces/{ws_id}/documents/upload",
            files={"file": (fname, raw, mime)},
            data={"title": title, "doc_role": role, "version_label": "v1"},
        )
        assert r.status_code == 201, r.text

    # Initial analyze discovers tables & flags renamed columns for builder mapping
    an1 = await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")
    assert an1.status_code == 200, an1.text
    avail = an1.json()["onboarding_state"]["available_schema_tables"]
    assert "ops_daily_fact" in avail and "ops_incident_log" in avail
    assert "pkg_delivered_ok" in avail["ops_daily_fact"]

    # Builder maps completely renamed columns, composite hierarchy & event columns via UI API (ZERO SQL)
    mapped = await client.put(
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
    assert mapped.status_code == 200, mapped.text

    # Business user sets calendar/timezone & confirms all open questions
    await client.patch(
        f"/api/modeling/workspaces/{ws_id}",
        json={
            "business_settings": {
                "timezone": "Asia/Shanghai",
                "calendar_ref": "logistics_7d",
                "shift_mode": "continuous_24h",
                "business_day_cutoff_hour": 0,
                "event_window_lag_periods": 0,
            }
        },
    )
    det = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    for q in det["questions"]:
        if q["status"] != "open":
            continue
        opt = "strict_same_period_only" if q["question_key"] == "event_window_and_verification_boundary" else (
            q.get("recommended_option") or (q["options"][0]["key"] if q["options"] else None)
        )
        rr = await client.post(
            f"/api/modeling/workspaces/{ws_id}/questions/{q['id']}/resolve",
            json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
        )
        assert rr.status_code == 200, rr.text

    # Verify against 5 independent multi-depot rows (`WH01` 90/90/80, `WH02` 90/90)
    ver = await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})
    assert ver.status_code == 200, ver.text
    det_v = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    primary = next(
        c for c in det_v["candidates"]
        if c["kind"] == "metric" and c["candidate_key"] == "cand_ops_daily_fact_rate"
    )
    assert primary["verification_status"] == "verified", primary["verification_report"]
    assert primary["verification_report"]["coverage"]["verified_count"] == 5
    assert primary["verification_report"]["coverage"]["required_count"] == 5

    # Preview & Publish
    pub_keys = [
        c["candidate_key"]
        for c in det_v["candidates"]
        if c["status"] != "rejected" and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    prev = await client.post(
        f"/api/modeling/workspaces/{ws_id}/impact-preview",
        json={"selected_candidate_keys": pub_keys},
    )
    assert prev.status_code == 200 and prev.json()["can_publish"] is True, prev.text

    pub = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={
            "expected_revision": det_v["revision"],
            "selected_candidate_keys": pub_keys,
            "request_id": f"pub_log_{ws_id}",
            "reason": "匿名字段物流履约率发布",
        },
    )
    assert pub.status_code == 200, pub.text

    # Verify persisted SemanticMetric & CanonicalEntity preserve composite hub_zone + depot_id & lag=0
    metrics = (await session.execute(select(SemanticMetric))).scalars().all()
    assert any(m.key == "cand_ops_daily_fact_rate" for m in metrics)
    entities = (await session.execute(select(CanonicalEntity))).scalars().all()
    assert len(entities) >= 1
    ev_bindings = [b for e in entities for b in (e.event_bindings or [])]
    assert ev_bindings, "expected published event binding on canonical entity"
    assert ev_bindings[0].get("table_name") == "ops_incident_log"
    assert ev_bindings[0].get("entity_column") == "depot_id"
    assert ev_bindings[0].get("event_type_column") == "issue_cat"
    assert ev_bindings[0].get("event_window_lag_periods") == 0
    scope_cols = ev_bindings[0].get("scope_columns") or {}
    assert scope_cols.get("hub_zone") == "hub_zone"


# ---------------------------------------------------------------------------
# 5. Role Permission Boundaries (Business User vs Builder)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onboarding_role_boundaries_business_user_vs_builder(
    iso_env,
    monkeypatch: pytest.MonkeyPatch,
):
    _, client, tmp_path = iso_env

    # Builder creates datasource + workspace first
    monkeypatch.setattr(
        deps,
        "current_principal",
        lambda: deps.Principal(username="impl_builder", role="builder", verified=True, mode="local"),
    )
    db_path = tmp_path / "rbac_ro.db"
    _make_sqlite_db(db_path, with_tables=True)
    ds = await client.post(
        "/api/datasources",
        json={"name": "rbac_ro_ds", "kind": "sqlite", "database": str(db_path), "readonly": True},
    )
    assert ds.status_code == 201
    ds_id = ds.json()["id"]

    ws = await client.post(
        "/api/modeling/workspaces",
        json={"name": "权限边界核查空间", "domain_label": "通用", "source_ids": [ds_id]},
    )
    assert ws.status_code == 201
    ws_id = ws.json()["id"]

    # Switch to Business User (`role="user"`)
    monkeypatch.setattr(
        deps,
        "current_principal",
        lambda: deps.Principal(username="biz_alice", role="user", verified=True, mode="local"),
    )

    # Business user CAN view workspace, download samples, upload docs, save business calendar & draft checkpoint
    det = await client.get(f"/api/modeling/workspaces/{ws_id}")
    assert det.status_code == 200
    det_body = det.json()
    assert det_body["caller_role"] == "business_user"
    assert det_body["can_publish"] is False
    assert det_body["can_view_technical"] is False
    # Physical schema columns MUST be hidden from non-technical business user
    assert det_body["onboarding_state"]["available_schema_tables"] == {}

    assert (await client.get("/api/modeling/samples")).status_code == 200

    # Business user CAN update business calendar & save checkpoint
    ok_patch = await client.patch(
        f"/api/modeling/workspaces/{ws_id}",
        json={
            "business_settings": {"timezone": "Asia/Shanghai", "calendar_ref": "factory_2shift", "business_day_cutoff_hour": 8},
            "draft_checkpoint": {"last_active_tab": "questions", "draft_note": "业务已确认班次"},
        },
    )
    assert ok_patch.status_code == 200, ok_patch.text

    # Business user is BLOCKED (403) from technical / builder-only mutations
    assert (
        await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"source_ids": [ds_id]})
    ).status_code == 403
    assert (
        await client.patch(
            f"/api/modeling/workspaces/{ws_id}",
            json={"business_settings": {"stored_timezone": "UTC", "timestamp_kind": "naive_with_stored_tz"}},
        )
    ).status_code == 403
    assert (
        await client.put(f"/api/modeling/workspaces/{ws_id}/field-mappings", json={"date_column": "dt"})
    ).status_code == 403
    assert (
        await client.post(
            f"/api/modeling/workspaces/{ws_id}/publish",
            json={
                "expected_revision": det_body["revision"],
                "selected_candidate_keys": ["cand_dummy"],
                "request_id": "req_rbac_check",
            },
        )
    ).status_code == 403
    assert (
        await client.post("/api/modeling/demo/seed")
    ).status_code == 403


async def test_saved_connection_health_and_synced_structure_are_separate(iso_env):
    session, client, tmp_path = iso_env
    db = tmp_path / "sales.db"
    _make_sqlite_db(db)
    config = {"name": "sales", "kind": "sqlite", "database": str(db), "readonly": True}
    assert (await client.post("/api/datasources/preflight", json=config)).json()["ok"]
    source = (await client.post("/api/datasources", json=config)).raise_for_status().json()
    assert source["last_check_ok"] and source["last_checked_at"]
    ds_id = source["id"]
    created = (await client.post("/api/modeling/workspaces", json={
        "name": "营业日报", "source_ids": [ds_id],
    })).raise_for_status().json()
    path = f"/api/modeling/workspaces/{created['id']}"

    async def state():
        body = (await client.get(path)).raise_for_status().json()["onboarding_state"]
        return body["linked_sources"][0], body["steps"][0]["status"]

    probe = (await client.post(f"/api/datasources/{ds_id}/preflight")).raise_for_status().json()
    assert probe["ok"] and "预览" in probe["summary"] and "同步表结构" in probe["next_action"]
    linked, status = await state()
    assert status == "blocked" and not linked["ready"] and not linked["schema_synced_at"]
    assert linked["last_check_ok"] and linked["last_checked_at"]

    # Reusing the saved source loads its schema. Later checks must label cached counts.
    (await client.patch(path, json={"source_ids": [ds_id]})).raise_for_status()
    linked, status = await state()
    assert status == "done" and linked["ready"] and linked["schema_synced_at"]
    checked = (await client.post(f"/api/datasources/{ds_id}/preflight")).raise_for_status().json()
    assert checked["ok"] and "上次同步" in checked["summary"]
    assert "保存并关联" not in checked["next_action"]

    row = await session.get(DataSource, ds_id)
    row.last_check = {"ok": False, "error": "连接超时"}
    await session.commit()
    linked, status = await state()
    assert status == "blocked" and not linked["ready"] and linked["table_count"] == 1
    assert linked["last_error"] == "连接超时"
    row.last_check = None
    row.enabled = False
    await session.commit()
    linked, status = await state()
    assert status == "blocked" and not linked["enabled"] and not linked["ready"]
