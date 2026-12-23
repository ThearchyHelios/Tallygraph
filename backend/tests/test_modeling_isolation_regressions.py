"""Workspace ownership, publication rollback, and data source replacement.

Self-contained with independent synthetic datasets and expectations (ZERO dependency on `outputs/`
or machine-specific paths; per-test isolated SQLite app DB and upload directory).

Covers:
1. Cross-workspace publish isolation & safe ownership/version-verified rollback
   - Two independent workspaces with identical physical table/column names and different datasources
   - Same-workspace 2nd publish, concurrent publish (`asyncio.gather`), alternating A/B rollback
   - Bound watch protection & explicit shared-target opt-in impact disclosure
   - Safe refusal on legacy/ambiguous ownership (`owner_workspace_id=None`) with remediation options
   - Rollback refusal on external version drift or ownership mismatch
2. Datasource replace/detach invalidation & unified write-time validation gates
   - Draft checkpoint/note-only edits do NOT force re-verification
   - Detaching sole datasource invalidates candidates and blocks preview, publish, and watch-draft
   - Preview-then-swap, stale-page submit (409), direct API publish (422), same-schema zero-delivery B
   - Verification against B reads B (fails old 90%/80% reference) -> updated reference recovers ->
     publishes reading B while preserving earlier snapshot & sealed history
3. Single source of truth for business calendar, timezone, cutoff, non-working days/dates,
   lag 0/1/2 event retrieval, DST transitions, and watch schedule inheritance
   - Invalid timezone & unsupported calendar_ref rejected with 422 on save
   - Order-independent lag 0/1/2 consistency (calendar-before-question & calendar-after-question)
   - Actual L3 event retrieval for an event existing ONLY 2 periods prior (`lag=2`)
   - Watch draft inherits America/New_York, 08:00 cutoff, workdays_mon_fri, non_working_days,
     explicit non_working_dates, and handles controlled-clock skips & DST spring-forward/fall-back
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
import sqlite3

from httpx import ASGITransport, AsyncClient
import openpyxl
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.data.semantic_metrics import create_metric
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.evaluator import (
    extract_skip_calendar_config,
    is_explicitly_skipped_period,
)
from app.monitoring.store import _compute_next_check_at
from tests.appdb import isolated_sqlite_app_db


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

RENAMED_ROLES = {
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
}


@pytest.fixture
async def iso_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTLAB_DISABLE_DOTENV", "1")
    async with isolated_sqlite_app_db(tmp_path) as session:
        async with AsyncClient(
            transport=ASGITransport(app=fastapi_app),
            base_url="http://test",
        ) as client:
            yield session, client, tmp_path


def _rewrite_xlsx_last_col(raw: bytes, value: float | int) -> bytes:
    wb = openpyxl.load_workbook(BytesIO(raw))
    sheet = wb.worksheets[0]
    for row in list(sheet.rows)[1:]:
        row[-1].value = value
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


def _rewrite_xlsx_with_lag2_event(raw: bytes, *, event_ts: str, event_code: str) -> bytes:
    """Replace ops_incident_log rows with a single controlled event at `event_ts`."""
    wb = openpyxl.load_workbook(BytesIO(raw))
    ev_sheet = wb["ops_incident_log"]
    if ev_sheet.max_row > 1:
        ev_sheet.delete_rows(2, ev_sheet.max_row)
    ev_sheet.append(["LOG-LAG2-01", event_ts, "EAST", "WH01", event_code, 75, "受控滞后窗口测试事件"])
    out = BytesIO()
    wb.save(out)
    wb.close()
    return out.getvalue()


async def _prepare_verified_logistics_ws(
    client: AsyncClient,
    *,
    tag: str,
    data_bytes: bytes,
    spec_bytes: bytes,
    ref_bytes: bytes,
    business_settings: dict | None = None,
    confirm_before_settings: bool = False,
) -> tuple[str, str, dict]:
    up = await client.post(
        "/api/datasources/upload",
        files={"file": (f"{tag}.xlsx", data_bytes, XLSX_MIME)},
        data={"name": f"src_{tag}"},
    )
    assert up.status_code == 201, up.text
    ds_id = up.json()["source"]["id"]

    ws = await client.post(
        "/api/modeling/workspaces",
        json={"name": f"仓配履约空间_{tag}", "domain_label": "供应链物流", "source_ids": [ds_id]},
    )
    assert ws.status_code == 201, ws.text
    ws_id = ws.json()["id"]

    for fname, raw, mime, role in [
        (f"{tag}_spec.docx", spec_bytes, DOCX_MIME, "business_spec"),
        (f"{tag}_ref.xlsx", ref_bytes, XLSX_MIME, "reference_answer"),
    ]:
        dr = await client.post(
            f"/api/modeling/workspaces/{ws_id}/documents/upload",
            files={"file": (fname, raw, mime)},
            data={"title": fname, "doc_role": role, "version_label": "v1"},
        )
        assert dr.status_code == 201, dr.text

    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")).status_code == 200
    assert (await client.put(f"/api/modeling/workspaces/{ws_id}/field-mappings", json=RENAMED_ROLES)).status_code == 200

    if business_settings and not confirm_before_settings:
        pr = await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"business_settings": business_settings})
        assert pr.status_code == 200, pr.text

    det = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    for q in det["questions"]:
        if q["status"] != "open":
            continue
        opt = q.get("recommended_option") or q["options"][0]["key"]
        rr = await client.post(
            f"/api/modeling/workspaces/{ws_id}/questions/{q['id']}/resolve",
            json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
        )
        assert rr.status_code == 200, rr.text

    if business_settings and confirm_before_settings:
        pr = await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"business_settings": business_settings})
        assert pr.status_code == 200, pr.text

    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})).status_code == 200
    detail = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    return ws_id, ds_id, detail


def _publishable_keys(detail: dict) -> list[str]:
    return [
        c["candidate_key"]
        for c in detail["candidates"]
        if c["status"] != "rejected"
        and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]


# ---------------------------------------------------------------------------
# Cross-Workspace Publish Isolation & Safe Ownership/Version Rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_isolation_1_cross_workspace_publish_isolation_and_safe_rollback(iso_env):
    session, client, _ = iso_env

    data_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content
    data_b = _rewrite_xlsx_last_col(data_a, 55)
    ref_b = _rewrite_xlsx_last_col(ref_a, 55)

    # 1. Workspace A publishes (WH01: 90.0 -> 80.0)
    ws_a, ds_a, det_a = await _prepare_verified_logistics_ws(
        client, tag="ws_a", data_bytes=data_a, spec_bytes=spec, ref_bytes=ref_a,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )
    keys_a = _publishable_keys(det_a)
    pub_a = await client.post(
        f"/api/modeling/workspaces/{ws_a}/publish",
        json={"expected_revision": det_a["revision"], "selected_candidate_keys": keys_a, "request_id": "pub_a_1"},
    )
    assert pub_a.status_code == 200, pub_a.text
    det_a_pub = (await client.get(f"/api/modeling/workspaces/{ws_a}")).json()
    mkey_a = next(c["target_ref"] for c in det_a_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")

    # Verify A's live values (90.0 -> 80.0)
    diag_a1 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mkey_a, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    assert round(diag_a1["base_value"], 2) == 90.0
    assert round(diag_a1["target_value"], 2) == 80.0
    metric_a_before = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one()
    assert metric_a_before.owner_workspace_id == ws_a
    assert metric_a_before.version == 1

    # 2. Workspace B publishes SAME table/column names with different data (55.0 -> 55.0) — default independent!
    ws_b, ds_b, det_b = await _prepare_verified_logistics_ws(
        client, tag="ws_b", data_bytes=data_b, spec_bytes=spec, ref_bytes=ref_b,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )
    keys_b = _publishable_keys(det_b)
    prev_b = await client.post(
        f"/api/modeling/workspaces/{ws_b}/impact-preview",
        json={"selected_candidate_keys": keys_b},
    )
    assert prev_b.status_code == 200 and prev_b.json()["can_publish"] is True, prev_b.text
    pub_b = await client.post(
        f"/api/modeling/workspaces/{ws_b}/publish",
        json={"expected_revision": det_b["revision"], "selected_candidate_keys": keys_b, "request_id": "pub_b_1"},
    )
    assert pub_b.status_code == 200, pub_b.text
    assert pub_b.json()["applied_summary"]["metrics_updated"] == []
    assert len(pub_b.json()["applied_summary"]["metrics_created"]) == 3

    det_b_pub = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    mkey_b = next(c["target_ref"] for c in det_b_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    f1_b = next(c["target_ref"] for c in det_b_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate_f1")
    f2_b = next(c["target_ref"] for c in det_b_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate_f2")
    ekey_b = next(c["target_ref"] for c in det_b_pub["candidates"] if c["candidate_key"] == "ent_depot_id")
    assert mkey_b != mkey_a
    assert f1_b != "cand_ops_daily_fact_rate_f1"
    assert f2_b != "cand_ops_daily_fact_rate_f2"
    assert ekey_b != "ent_depot_id"

    # A is completely untouched (still version 1, source A, enabled, 90.0 -> 80.0); B computes 55.0 -> 55.0
    session.expire_all()
    metric_a_after_b = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one()
    metric_b = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_b))).scalar_one()
    assert metric_a_after_b.id == metric_a_before.id
    assert metric_a_after_b.version == 1
    assert metric_a_after_b.source_id == ds_a
    assert metric_a_after_b.status == "enabled"
    assert metric_b.owner_workspace_id == ws_b
    assert metric_b.source_id == ds_b
    assert {lk["target_metric_key"] for lk in (metric_b.links or [])} == {f1_b, f2_b}
    ent_b = (await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey_b))).scalar_one()
    assert ent_b.owner_workspace_id == ws_b
    assert ent_b.event_bindings and ent_b.event_bindings[0]["source_id"] == ds_b

    diag_a2 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mkey_a, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    diag_b1 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mkey_b, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    assert round(diag_a2["base_value"], 2) == 90.0 and round(diag_a2["target_value"], 2) == 80.0
    assert round(diag_b1["base_value"], 2) == 55.0 and round(diag_b1["target_value"], 2) == 55.0

    # 3. Same-workspace 2nd publish on B updates B's own metrics in-place (version 1 -> 2), never touching A
    pub_b2 = await client.post(
        f"/api/modeling/workspaces/{ws_b}/publish",
        json={"expected_revision": det_b_pub["revision"], "selected_candidate_keys": keys_b, "request_id": "pub_b_2"},
    )
    assert pub_b2.status_code == 200, pub_b2.text
    assert mkey_b in pub_b2.json()["applied_summary"]["metrics_updated"]
    session.expire_all()
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_b))).scalar_one().version == 2
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one().version == 1

    # 4. Roll back A v1 -> disables ONLY A; B stays enabled and computes 55.0 -> 55.0!
    rb_a = await client.post(
        f"/api/modeling/workspaces/{ws_a}/rollback",
        json={"expected_revision": det_a_pub["revision"], "target_snapshot_version": 1, "request_id": "rb_a_1"},
    )
    assert rb_a.status_code == 200, rb_a.text
    session.expire_all()
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one().status == "disabled"
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_b))).scalar_one().status == "enabled"
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == f1_b))).scalar_one().status == "enabled"
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == f2_b))).scalar_one().status == "enabled"
    diag_b_after_rba = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mkey_b, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    assert round(diag_b_after_rba["base_value"], 2) == 55.0 and round(diag_b_after_rba["target_value"], 2) == 55.0

    # 5. Rollback version-mismatch guard: rolling back B v1 while B is at v2 MUST safely refuse (409)!
    det_b2 = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    rb_b_old = await client.post(
        f"/api/modeling/workspaces/{ws_b}/rollback",
        json={"expected_revision": det_b2["revision"], "target_snapshot_version": 1, "request_id": "rb_b_old_fail"},
    )
    assert rb_b_old.status_code == 409, rb_b_old.text

    # Rolling back B's latest snapshot (v2) succeeds and restores version cleanly
    rb_b2 = await client.post(
        f"/api/modeling/workspaces/{ws_b}/rollback",
        json={"expected_revision": det_b2["revision"], "target_snapshot_version": 2, "request_id": "rb_b_2"},
    )
    assert rb_b2.status_code == 200, rb_b2.text

    # 6. Legacy/Ambiguous unowned object protection (`owner_workspace_id=None`)
    # Create an unowned legacy metric on a separate datasource occupying key `cand_ops_daily_fact_rate`
    # (simulate legacy manual metric with unknown workspace ownership)
    up_leg = await client.post(
        "/api/datasources/upload",
        files={"file": ("legacy.xlsx", data_a, XLSX_MIME)},
        data={"name": "src_legacy_unowned"},
    )
    assert up_leg.status_code == 201
    ds_leg = up_leg.json()["source"]["id"]
    # Insert unowned metric at a colliding key we will test with Workspace C
    ws_c, _, det_c = await _prepare_verified_logistics_ws(
        client, tag="ws_c", data_bytes=data_a, spec_bytes=spec, ref_bytes=ref_a,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )
    # Remove A's disabled metric key and replace with an UNOWNED legacy metric (`owner_workspace_id=None`)
    old_a = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one()
    old_a.owner_workspace_id = None
    old_a.source_id = ds_leg
    old_a.status = "enabled"
    await session.commit()

    keys_c = _publishable_keys(det_c)
    prev_c = await client.post(
        f"/api/modeling/workspaces/{ws_c}/impact-preview",
        json={"selected_candidate_keys": keys_c},
    )
    assert prev_c.status_code == 200
    assert prev_c.json()["can_publish"] is False
    assert any(b["code"] == "ambiguous_target_ownership" for b in prev_c.json()["blockers"]), prev_c.json()["blockers"]

    pub_c_blocked = await client.post(
        f"/api/modeling/workspaces/{ws_c}/publish",
        json={"expected_revision": det_c["revision"], "selected_candidate_keys": keys_c, "request_id": "pub_c_blocked"},
    )
    assert pub_c_blocked.status_code == 422
    # Legacy unowned metric remains untouched and enabled!
    session.expire_all()
    leg_after = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one()
    assert leg_after.source_id == ds_leg and leg_after.status == "enabled"

    # Explicit isolation option allows Workspace C to publish independently while preserving legacy metric!
    pub_c_iso = await client.post(
        f"/api/modeling/workspaces/{ws_c}/publish",
        json={
            "expected_revision": det_c["revision"],
            "selected_candidate_keys": keys_c,
            "request_id": "pub_c_iso",
            "isolate_legacy_conflicts": True,
        },
    )
    assert pub_c_iso.status_code == 200, pub_c_iso.text
    det_c_pub = (await client.get(f"/api/modeling/workspaces/{ws_c}")).json()
    mkey_c = next(c["target_ref"] for c in det_c_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert mkey_c != mkey_a
    session.expire_all()
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one().source_id == ds_leg
    assert (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_c))).scalar_one().owner_workspace_id == ws_c


@pytest.mark.asyncio
async def test_isolation_1_concurrent_cross_workspace_publish_isolated(iso_env):
    session, client, _ = iso_env
    data_1 = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref_1 = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content
    data_2 = _rewrite_xlsx_last_col(data_1, 55)
    ref_2 = _rewrite_xlsx_last_col(ref_1, 55)

    ws1, ds1, det1 = await _prepare_verified_logistics_ws(
        client, tag="conc_1", data_bytes=data_1, spec_bytes=spec, ref_bytes=ref_1,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )
    ws2, ds2, det2 = await _prepare_verified_logistics_ws(
        client, tag="conc_2", data_bytes=data_2, spec_bytes=spec, ref_bytes=ref_2,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )

    r1, r2 = await asyncio.gather(
        client.post(
            f"/api/modeling/workspaces/{ws1}/publish",
            json={"expected_revision": det1["revision"], "selected_candidate_keys": _publishable_keys(det1), "request_id": "conc_pub_1"},
        ),
        client.post(
            f"/api/modeling/workspaces/{ws2}/publish",
            json={"expected_revision": det2["revision"], "selected_candidate_keys": _publishable_keys(det2), "request_id": "conc_pub_2"},
        ),
    )
    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text

    d1 = (await client.get(f"/api/modeling/workspaces/{ws1}")).json()
    d2 = (await client.get(f"/api/modeling/workspaces/{ws2}")).json()
    mk1 = next(c["target_ref"] for c in d1["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    mk2 = next(c["target_ref"] for c in d2["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert mk1 != mk2
    session.expire_all()
    m1 = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mk1))).scalar_one()
    m2 = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mk2))).scalar_one()
    assert m1.source_id == ds1 and m1.owner_workspace_id == ws1
    assert m2.source_id == ds2 and m2.owner_workspace_id == ws2


# ---------------------------------------------------------------------------
# Datasource Replace / Detach Invalidation & Unified Write-Time Gates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_isolation_2_datasource_replace_detach_invalidation_and_write_time_gates(iso_env):
    session, client, _ = iso_env
    data_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content
    data_b_zero = _rewrite_xlsx_last_col(data_a, 0)
    ref_b_zero = _rewrite_xlsx_last_col(ref_a, 0)

    ws_id, ds_a, det = await _prepare_verified_logistics_ws(
        client, tag="swap_gate", data_bytes=data_a, spec_bytes=spec, ref_bytes=ref_a,
        business_settings={"timezone": "Asia/Shanghai", "event_window_lag_periods": 0},
    )
    keys = _publishable_keys(det)

    # 1. Draft-note-only edit MUST NOT invalidate verification or block publish!
    note_patch = await client.patch(
        f"/api/modeling/workspaces/{ws_id}",
        json={"draft_checkpoint": {"last_active_tab": "verify", "draft_note": "仅更新草稿备注不应触发重算"}},
    )
    assert note_patch.status_code == 200
    det_note = note_patch.json()
    m_note = next(c for c in det_note["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert m_note["verification_status"] == "verified"
    prev_note = await client.post(f"/api/modeling/workspaces/{ws_id}/impact-preview", json={"selected_candidate_keys": keys})
    assert prev_note.status_code == 200 and prev_note.json()["can_publish"] is True

    # 2. Detach sole datasource (`source_ids=[]`) -> MUST invalidate candidates & block preview, publish, watch-draft!
    detach_res = await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"source_ids": []})
    assert detach_res.status_code == 200
    det_detached = detach_res.json()
    m_det = next(c for c in det_detached["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert m_det["verification_status"] == "unverified"
    prev_det = await client.post(f"/api/modeling/workspaces/{ws_id}/impact-preview", json={"selected_candidate_keys": keys})
    assert prev_det.status_code == 200
    assert prev_det.json()["can_publish"] is False
    assert any(b["code"] == "no_datasource_linked" for b in prev_det.json()["blockers"])
    pub_det = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det_detached["revision"], "selected_candidate_keys": keys, "request_id": "pub_empty_fail"},
    )
    assert pub_det.status_code == 422
    wd_det = await client.post(
        f"/api/modeling/workspaces/{ws_id}/watch-draft",
        json={"candidate_key": "cand_ops_daily_fact_rate", "name": "空源禁建监控", "scope": {"hub_zone": "EAST", "depot_id": "WH01"}},
    )
    assert wd_det.status_code == 422

    # 3. Re-attach A, re-verify, and publish v1 cleanly (so we can verify old snapshot survives subsequent swap!)
    assert (await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"source_ids": [ds_a]})).status_code == 200
    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})).status_code == 200
    det_v1 = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    pub_v1 = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det_v1["revision"], "selected_candidate_keys": _publishable_keys(det_v1), "request_id": "pub_v1_ok"},
    )
    assert pub_v1.status_code == 200, pub_v1.text
    det_after_v1 = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    stale_rev_before_swap = det_after_v1["revision"]

    # 4. Preview-then-swap to same-schema zero-delivery source B!
    up_b = await client.post(
        "/api/datasources/upload",
        files={"file": ("zero_b.xlsx", data_b_zero, XLSX_MIME)},
        data={"name": "src_swap_b_zero"},
    )
    assert up_b.status_code == 201
    ds_b = up_b.json()["source"]["id"]

    # Preview was green before swap
    assert (
        await client.post(f"/api/modeling/workspaces/{ws_id}/impact-preview", json={"selected_candidate_keys": keys})
    ).json()["can_publish"] is True

    # Swap A -> B
    swap_res = await client.patch(f"/api/modeling/workspaces/{ws_id}", json={"source_ids": [ds_b]})
    assert swap_res.status_code == 200
    det_swapped = swap_res.json()
    m_swapped = next(c for c in det_swapped["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert m_swapped["verification_status"] == "unverified"

    # Stale page submit (old expected_revision) -> 409 revision_conflict
    stale_pub = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": stale_rev_before_swap, "selected_candidate_keys": keys, "request_id": "pub_stale_409"},
    )
    assert stale_pub.status_code == 409

    # Direct API publish with fresh revision without re-verifying -> 422 blocked!
    direct_pub = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det_swapped["revision"], "selected_candidate_keys": keys, "request_id": "pub_swap_422"},
    )
    assert direct_pub.status_code == 422

    # Direct watch-draft after swap without re-verifying -> 422 blocked!
    wd_swap = await client.post(
        f"/api/modeling/workspaces/{ws_id}/watch-draft",
        json={"candidate_key": "cand_ops_daily_fact_rate", "name": "换源未复验禁建", "scope": {"hub_zone": "EAST", "depot_id": "WH01"}},
    )
    assert wd_swap.status_code == 422

    # 5. Re-verify against B with OLD reference report (90%/80%) -> MUST read B (0.00%) and FAIL!
    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})).status_code == 200
    det_b_fail = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    m_b_fail = next(c for c in det_b_fail["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert m_b_fail["verification_status"] == "failed"
    assert all(
        comp["candidate_value"] == 0.0
        for comp in m_b_fail["verification_report"]["comparisons"]
    )
    pub_b_fail = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det_b_fail["revision"], "selected_candidate_keys": keys, "request_id": "pub_b_fail_422"},
    )
    assert pub_b_fail.status_code == 422

    # Meanwhile previously published live metric v1 STILL points to source A (unchanged until v2 succeeds!)
    session.expire_all()
    m_live_v1 = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == "cand_ops_daily_fact_rate"))).scalar_one()
    assert m_live_v1.source_id == ds_a and m_live_v1.version == 1

    # 6. Upload corrected reference report for B (0.00%) -> re-verify -> recover & publish v2 reading B!
    # Replace workspace reference doc by uploading corrected version & re-verifying
    from app.db.models_modeling import ModelingSourceDoc
    old_refs = (
        await session.execute(
            select(ModelingSourceDoc).where(
                ModelingSourceDoc.workspace_id == ws_id,
                ModelingSourceDoc.doc_role == "reference_answer",
            )
        )
    ).scalars().all()
    for rdoc in old_refs:
        await session.delete(rdoc)
    await session.commit()

    up_ref_b = await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents/upload",
        files={"file": ("ref_b_zero.xlsx", ref_b_zero, XLSX_MIME)},
        data={"title": "B源零送达独立核对表", "doc_role": "reference_answer", "version_label": "v2"},
    )
    assert up_ref_b.status_code == 201, up_ref_b.text
    assert (await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})).status_code == 200
    det_b_ok = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    m_b_ok = next(c for c in det_b_ok["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert m_b_ok["verification_status"] == "verified"

    pub_v2 = await client.post(
        f"/api/modeling/workspaces/{ws_id}/publish",
        json={"expected_revision": det_b_ok["revision"], "selected_candidate_keys": _publishable_keys(det_b_ok), "request_id": "pub_v2_b_ok"},
    )
    assert pub_v2.status_code == 200, pub_v2.text
    assert pub_v2.json()["snapshot_version"] == 2
    session.expire_all()
    m_live_v2 = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == "cand_ops_daily_fact_rate"))).scalar_one()
    assert m_live_v2.source_id == ds_b and m_live_v2.version == 2


# ---------------------------------------------------------------------------
# Unified Calendar, Timezone, Lag 0/1/2, DST & Watch Schedule Inheritance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_calendar_unified_calendar_timezone_lag2_dst_and_watch_schedule(iso_env):
    session, client, _ = iso_env
    data_base = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content

    # Place an event ONLY 2 periods prior to 2026-12-11 (at 2026-12-09 10:00:00)
    data_lag2 = _rewrite_xlsx_with_lag2_event(data_base, event_ts="2026-12-09 10:00:00", event_code="TWO_DAY_PRECURSOR")

    # 1. Invalid timezone & unsupported calendar_ref MUST be rejected with 422 on save!
    ws_lag2, _, det_lag2 = await _prepare_verified_logistics_ws(
        client, tag="lag2_first", data_bytes=data_lag2, spec_bytes=spec, ref_bytes=ref,
        business_settings={
            "timezone": "Asia/Shanghai",
            "calendar_ref": "workdays_mon_fri",
            "non_working_days": ["Sat", "Sun"],
            "shift_mode": "continuous_24h",
            "business_day_cutoff_hour": 0,
            "event_window_lag_periods": 2,
        },
        confirm_before_settings=False,
    )
    bad_tz = await client.patch(
        f"/api/modeling/workspaces/{ws_lag2}",
        json={"business_settings": {"timezone": "Invalid/Zone"}},
    )
    assert bad_tz.status_code == 422, bad_tz.text
    bad_cal = await client.patch(
        f"/api/modeling/workspaces/{ws_lag2}",
        json={"business_settings": {"calendar_ref": "unsupported_lunar_calendar"}},
    )
    assert bad_cal.status_code == 422, bad_cal.text
    bad_date = await client.patch(
        f"/api/modeling/workspaces/{ws_lag2}",
        json={"business_settings": {"non_working_dates": ["not-a-date"]}},
    )
    assert bad_date.status_code == 422, bad_date.text

    # 2. Lag=2 set BEFORE answering question MUST NOT be downgraded to 1!
    ev_q = next(q for q in det_lag2["questions"] if q["question_key"] == "event_window_and_verification_boundary")
    assert ev_q["selected_option"] == "prev_2_periods_with_onsite_check"
    assert det_lag2["onboarding_state"]["business_settings"]["event_window_lag_periods"] == 2
    pub_lag2 = await client.post(
        f"/api/modeling/workspaces/{ws_lag2}/publish",
        json={"expected_revision": det_lag2["revision"], "selected_candidate_keys": _publishable_keys(det_lag2), "request_id": "pub_lag2"},
    )
    assert pub_lag2.status_code == 200, pub_lag2.text
    det_lag2_pub = (await client.get(f"/api/modeling/workspaces/{ws_lag2}")).json()
    mkey_lag2 = next(c["target_ref"] for c in det_lag2_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    ekey_lag2 = next(c["target_ref"] for c in det_lag2_pub["candidates"] if c["candidate_key"] == "ent_depot_id")
    session.expire_all()
    ent_lag2 = (await session.execute(select(CanonicalEntity).where(CanonicalEntity.key == ekey_lag2))).scalar_one()
    eb_lag2 = ent_lag2.event_bindings[0]
    assert eb_lag2["event_window_lag_periods"] == 2
    assert eb_lag2["non_working_days"] == ["Sat", "Sun"]
    assert eb_lag2["shift_mode"] == "continuous_24h"

    # Real L3 evidence retrieval with lag=2 MUST find `TWO_DAY_PRECURSOR` on 2026-12-09 for target 2026-12-11!
    diag_lag2 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mkey_lag2, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    ev_assocs = [a.get("event_type") for a in (diag_lag2.get("conclusions") or {}).get("evidenced_associations") or []]
    assert "TWO_DAY_PRECURSOR" in ev_assocs, diag_lag2.get("conclusions")

    # 3. Order-independence: confirm lag=0 first, THEN update calendar to lag=2 & cutoff=8 -> question & binding sync to lag=2!
    ws_late, _, det_late = await _prepare_verified_logistics_ws(
        client, tag="late_sync", data_bytes=data_lag2, spec_bytes=spec, ref_bytes=ref,
        business_settings={
            "timezone": "America/New_York",
            "calendar_ref": "workdays_mon_fri",
            "shift_mode": "two_shift",
            "business_day_cutoff_hour": 8,
            "non_working_days": ["Sat", "Sun"],
            "non_working_dates": ["2026-12-07"],
            "event_window_lag_periods": 2,
        },
        confirm_before_settings=True,
    )
    ev_q_late = next(q for q in det_late["questions"] if q["question_key"] == "event_window_and_verification_boundary")
    assert ev_q_late["selected_option"] == "prev_2_periods_with_onsite_check"
    pub_late = await client.post(
        f"/api/modeling/workspaces/{ws_late}/publish",
        json={"expected_revision": det_late["revision"], "selected_candidate_keys": _publishable_keys(det_late), "request_id": "pub_late"},
    )
    assert pub_late.status_code == 200, pub_late.text

    # 4. Watch draft inherits America/New_York, 08:00 cutoff, workdays_mon_fri, non_working_days & explicit holiday!
    wd = await client.post(
        f"/api/modeling/workspaces/{ws_late}/watch-draft",
        json={
            "candidate_key": "cand_ops_daily_fact_rate",
            "name": "美东工作日排班监控",
            "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
        },
    )
    assert wd.status_code == 201, wd.text
    assert wd.json()["auto_activated"] is False
    assert wd.json()["notifications_enabled"] is False
    watch_id = wd.json()["watch"]["id"]

    session.expire_all()
    ver = (
        await session.execute(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == watch_id))
    ).scalar_one()
    assert ver.timezone == "America/New_York"
    assert ver.calendar_ref == "workdays_mon_fri"
    tags, skip_weekends = extract_skip_calendar_config(ver.rule_config, ver.baseline_config)
    assert skip_weekends is True
    assert is_explicitly_skipped_period(
        "2026-12-05", calendar_tags=ver.calendar_tags, skip_calendar_tags=tags, skip_weekends=skip_weekends,
    ) is True  # Saturday skipped!
    assert is_explicitly_skipped_period(
        "2026-12-06", calendar_tags=ver.calendar_tags, skip_calendar_tags=tags, skip_weekends=skip_weekends,
    ) is True  # Sunday skipped!
    assert is_explicitly_skipped_period(
        "2026-12-07", calendar_tags=ver.calendar_tags, skip_calendar_tags=tags, skip_weekends=skip_weekends,
    ) is True  # Explicit non_working_date holiday Monday skipped!
    assert is_explicitly_skipped_period(
        "2026-12-08", calendar_tags=ver.calendar_tags, skip_calendar_tags=tags, skip_weekends=skip_weekends,
    ) is False  # Regular workday Tuesday NOT skipped!

    # Frozen event policy inside MetricWatchVersion matches 100%
    frozen_ebs = list((ver.rule_config or {}).get("_frozen_event_policy", {}).values())
    assert frozen_ebs
    assert frozen_ebs[0]["timezone"] == "America/New_York"
    assert frozen_ebs[0]["business_day_cutoff_hour"] == 8
    assert frozen_ebs[0]["calendar_ref"] == "workdays_mon_fri"
    assert frozen_ebs[0]["event_window_lag_periods"] == 2

    # 5. Controlled-clock due & skip verification including DST spring-forward & fall-back!
    # Case A: Friday 2026-12-04 08:05 EST (13:05 UTC) -> skips Sat 12-05, Sun 12-06, holiday Mon 12-07 -> Tue 2026-12-08 08:00 EST (13:00 UTC)
    next_after_fri = _compute_next_check_at(
        ver.schedule_config,
        ver.timezone,
        now=datetime(2026, 12, 4, 13, 5, tzinfo=timezone.utc),
        rule_config=ver.rule_config,
        baseline_config=ver.baseline_config,
        calendar_ref=ver.calendar_ref,
        calendar_tags=ver.calendar_tags,
    )
    assert next_after_fri == datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)

    # Case B: DST spring-forward (2026-03-08 America/New_York EST->EDT):
    # Friday 2026-03-06 08:05 EST (13:05 UTC) -> skips Sat/Sun -> Monday 2026-03-09 08:00 EDT (12:00 UTC!)
    next_dst_spring = _compute_next_check_at(
        ver.schedule_config,
        ver.timezone,
        now=datetime(2026, 3, 6, 13, 5, tzinfo=timezone.utc),
        rule_config=ver.rule_config,
        baseline_config=ver.baseline_config,
        calendar_ref=ver.calendar_ref,
        calendar_tags=ver.calendar_tags,
    )
    assert next_dst_spring == datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc)

    # Case C: DST fall-back (2026-11-01 America/New_York EDT->EST):
    # Friday 2026-10-30 08:05 EDT (12:05 UTC) -> skips Sat/Sun -> Monday 2026-11-02 08:00 EST (13:00 UTC!)
    next_dst_fall = _compute_next_check_at(
        ver.schedule_config,
        ver.timezone,
        now=datetime(2026, 10, 30, 12, 5, tzinfo=timezone.utc),
        rule_config=ver.rule_config,
        baseline_config=ver.baseline_config,
        calendar_ref=ver.calendar_ref,
        calendar_tags=ver.calendar_tags,
    )
    assert next_dst_fall == datetime(2026, 11, 2, 13, 0, tzinfo=timezone.utc)

    # Case D: Shanghai 08:00 cutoff attribution (07:30 belongs to prev day; 08:15 belongs to target day)
    data_cutoff = _rewrite_xlsx_with_lag2_event(data_base, event_ts="2026-12-11 07:30:00+08:00", event_code="BEFORE_8AM_CUTOFF")
    ws_cut, _, det_cut = await _prepare_verified_logistics_ws(
        client, tag="sh_cutoff", data_bytes=data_cutoff, spec_bytes=spec, ref_bytes=ref,
        business_settings={
            "timezone": "Asia/Shanghai",
            "calendar_ref": "factory_2shift",
            "shift_mode": "two_shift",
            "business_day_cutoff_hour": 8,
            "non_working_days": ["Sun"],
            "event_window_lag_periods": 0,
        },
        confirm_before_settings=False,
    )
    pub_cut = await client.post(
        f"/api/modeling/workspaces/{ws_cut}/publish",
        json={"expected_revision": det_cut["revision"], "selected_candidate_keys": _publishable_keys(det_cut), "request_id": "pub_cut"},
    )
    assert pub_cut.status_code == 200, pub_cut.text
    det_cut_pub = (await client.get(f"/api/modeling/workspaces/{ws_cut}")).json()
    mk_cut = next(c["target_ref"] for c in det_cut_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    # 2026-12-11 07:30+08:00 is BEFORE 08:00 cutoff -> belongs to business day 2026-12-10, NOT 2026-12-11 (with lag=0)!
    diag_11 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mk_cut, base_period="2026-12-04", target_period="2026-12-11",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    assocs_11 = [a.get("event_type") for a in (diag_11.get("conclusions") or {}).get("evidenced_associations") or []]
    assert "BEFORE_8AM_CUTOFF" not in assocs_11
    # On target_period=2026-12-10 (whose [08:00 12-10, 08:00 12-11) window CONTAINS 12-11 07:30), it IS found!
    diag_10 = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=mk_cut, base_period="2026-12-03", target_period="2026-12-10",
            scope={"hub_zone": "EAST", "depot_id": "WH01"}, force_drill=True,
        ),
    )
    assocs_10 = [a.get("event_type") for a in (diag_10.get("conclusions") or {}).get("evidenced_associations") or []]
    assert "BEFORE_8AM_CUTOFF" in assocs_10

    # Verify Sunday-only non_working_days skip policy (Sat NOT skipped, Sun IS skipped)
    wd_sun = await client.post(
        f"/api/modeling/workspaces/{ws_cut}/watch-draft",
        json={"candidate_key": "cand_ops_daily_fact_rate", "name": "仅跳周日监控", "scope": {"hub_zone": "EAST", "depot_id": "WH01"}},
    )
    assert wd_sun.status_code == 201, wd_sun.text
    ver_sun = (
        await session.execute(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == wd_sun.json()["watch"]["id"]))
    ).scalar_one()
    from app.monitoring.evaluator import extract_full_calendar_policy

    full_pol = extract_full_calendar_policy(
        ver_sun.rule_config, ver_sun.baseline_config,
        calendar_ref=ver_sun.calendar_ref, calendar_tags=ver_sun.calendar_tags,
    )
    assert is_explicitly_skipped_period(
        "2026-12-05", calendar_tags=ver_sun.calendar_tags, **full_pol,
    ) is False  # Saturday IS a working day
    assert is_explicitly_skipped_period(
        "2026-12-06", calendar_tags=ver_sun.calendar_tags, **full_pol,
    ) is True   # Sunday IS skipped!


@pytest.mark.asyncio
async def test_isolation_1_bound_watch_isolation_shared_preview_and_scheduler_skip_clock(iso_env):
    """Verify bound-watch isolation, explicit share_or_upgrade preview disclosure, alternating rollback,
    and controlled-clock `monitoring_scheduler_tick` skip behavior on weekends & explicit non_working_dates."""
    from app.db.models_monitoring import MetricWatch
    from app.monitoring.store import transition_watch_state
    from app.monitoring.worker import monitoring_scheduler_tick

    session, client, _ = iso_env
    data_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/data_xlsx")).content
    spec = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/spec_docx")).content
    ref_a = (await client.get("/api/modeling/samples/logistics_sla_renamed_pack/download/reference_xlsx")).content
    data_b, ref_b = _rewrite_xlsx_last_col(data_a, 55), _rewrite_xlsx_last_col(ref_a, 55)

    # 1. Publish Workspace A (America/New_York, Mon-Fri, holiday 2026-12-07) & bind an active/shadow watch to A
    ws_a, ds_a, det_a = await _prepare_verified_logistics_ws(
        client, tag="bound_a", data_bytes=data_a, spec_bytes=spec, ref_bytes=ref_a,
        business_settings={
            "timezone": "America/New_York",
            "calendar_ref": "workdays_mon_fri",
            "non_working_days": ["Sat", "Sun"],
            "non_working_dates": ["2026-12-07"],
            "shift_mode": "two_shift",
            "business_day_cutoff_hour": 8,
            "event_window_lag_periods": 0,
        },
    )
    pub_a = await client.post(
        f"/api/modeling/workspaces/{ws_a}/publish",
        json={"expected_revision": det_a["revision"], "selected_candidate_keys": _publishable_keys(det_a), "request_id": "pub_bound_a"},
    )
    assert pub_a.status_code == 200, pub_a.text
    det_a_pub = (await client.get(f"/api/modeling/workspaces/{ws_a}")).json()
    mkey_a = next(c["target_ref"] for c in det_a_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")

    wd_a = await client.post(
        f"/api/modeling/workspaces/{ws_a}/watch-draft",
        json={"candidate_key": "cand_ops_daily_fact_rate", "name": "工作区A受保护监控", "scope": {"hub_zone": "EAST", "depot_id": "WH01"}},
    )
    assert wd_a.status_code == 201, wd_a.text
    watch_a_id = wd_a.json()["watch"]["id"]

    # 2. Workspace B with identical table/columns:
    ws_b, ds_b, det_b = await _prepare_verified_logistics_ws(
        client, tag="bound_b", data_bytes=data_b, spec_bytes=spec, ref_bytes=ref_b,
    )
    keys_b = _publishable_keys(det_b)

    # 2a. Default isolated preview MUST NOT touch A's watch
    prev_iso = (
        await client.post(
            f"/api/modeling/workspaces/{ws_b}/impact-preview",
            json={"selected_candidate_keys": keys_b},
        )
    ).json()
    assert prev_iso["can_publish"] is True
    assert prev_iso["affected_watches"] == []

    # 2b. Explicit share_or_upgrade targeting A's metric MUST disclose A's watch & warn clearly!
    prev_shared = (
        await client.post(
            f"/api/modeling/workspaces/{ws_b}/impact-preview",
            json={
                "selected_candidate_keys": keys_b,
                "ownership_mode": "share_or_upgrade",
                "explicit_shared_target_keys": [mkey_a],
            },
        )
    ).json()
    assert any(w["watch_id"] == watch_a_id for w in prev_shared["affected_watches"]), prev_shared
    assert any("显式共享更新" in w and ws_a in w for w in prev_shared["warnings"]), prev_shared

    # 2c. Publish B in default isolated mode, then roll back B (alternating rollback!) -> A & A's watch remain intact!
    pub_b = await client.post(
        f"/api/modeling/workspaces/{ws_b}/publish",
        json={"expected_revision": det_b["revision"], "selected_candidate_keys": keys_b, "request_id": "pub_bound_b"},
    )
    assert pub_b.status_code == 200, pub_b.text
    det_b_pub = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    mkey_b = next(c["target_ref"] for c in det_b_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    assert mkey_b != mkey_a

    rb_b = await client.post(
        f"/api/modeling/workspaces/{ws_b}/rollback",
        json={"expected_revision": det_b_pub["revision"], "target_snapshot_version": 1, "request_id": "rb_bound_b"},
    )
    assert rb_b.status_code == 200, rb_b.text
    session.expire_all()
    m_a_after = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_a))).scalar_one()
    m_b_after = (await session.execute(select(SemanticMetric).where(SemanticMetric.key == mkey_b))).scalar_one()
    w_a_after = await session.get(MetricWatch, watch_a_id)
    assert m_a_after.status == "enabled" and m_a_after.source_id == ds_a
    assert m_b_after.status == "disabled"
    assert w_a_after is not None and w_a_after.metric_key == mkey_a

    # 3. Controlled-clock scheduler tick test on A's watch:
    # Transition A's watch to shadow at Friday 2026-12-04 08:05 EST (13:05 UTC).
    # Sat 12-05, Sun 12-06, holiday Mon 12-07 are skipped -> next_check_at = Tue 2026-12-08 08:00 EST (13:00 UTC)!
    await transition_watch_state(
        session,
        watch_id=watch_a_id,
        expected_revision=wd_a.json()["watch"]["revision"],
        target_state="shadow",
        version=1,
    )
    w_obj = await session.get(MetricWatch, watch_a_id)
    assert w_obj is not None
    # Pin next_check_at using controlled Friday post-cutoff timestamp
    ver_a = (await session.execute(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == watch_a_id))).scalar_one()
    w_obj.next_check_at = _compute_next_check_at(
        ver_a.schedule_config,
        ver_a.timezone,
        now=datetime(2026, 12, 4, 13, 5, tzinfo=timezone.utc),
        rule_config=ver_a.rule_config,
        baseline_config=ver_a.baseline_config,
        calendar_ref=ver_a.calendar_ref,
        calendar_tags=ver_a.calendar_tags,
    )
    await session.commit()
    assert w_obj.next_check_at == datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)

    # Tick on Saturday 2026-12-05 08:05 EST (13:05 UTC) & holiday Monday 2026-12-07 08:05 EST (13:05 UTC) -> MUST NOT fire!
    t_sat = await monitoring_scheduler_tick(now=datetime(2026, 12, 5, 13, 5, tzinfo=timezone.utc))
    assert not any(h.startswith(f"watch:{watch_a_id}") for h in t_sat)
    t_hol = await monitoring_scheduler_tick(now=datetime(2026, 12, 7, 13, 5, tzinfo=timezone.utc))
    assert not any(h.startswith(f"watch:{watch_a_id}") for h in t_hol)

    # Tick on Tuesday 2026-12-08 08:01 EST (13:01 UTC) -> FIRES cleanly & advances to Wed 2026-12-09 08:00 EST (13:00 UTC)!
    t_tue = await monitoring_scheduler_tick(now=datetime(2026, 12, 8, 13, 1, tzinfo=timezone.utc))
    assert f"watch:{watch_a_id}" in t_tue
    session.expire_all()
    w_after_tue = await session.get(MetricWatch, watch_a_id)
    assert w_after_tue is not None
    assert w_after_tue.next_check_at == datetime(2026, 12, 9, 13, 0, tzinfo=timezone.utc)

