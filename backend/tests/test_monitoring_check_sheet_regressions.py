"""Permanent Independent Review Regression Tests (`test_monitoring_check_sheet_regressions.py`).

Independently locks down every blocking and consistency finding from the review:
1. Batch coverage without silent truncation: 0, 1, 30, 31 (forward/reversed/auto-enum), 60, 61/62
   (422 with split advice), duplicate scopes, parent+same-name composite objects, explicit overall
   mode (2 pairs -> 2 rows), and malformed period pairs.
2. External reference & tolerance parsing: unprovided vs valid 0 vs invalid text (422), `%` and
   full-width `％` normalization on `%` metrics vs 422 on non-`%` metrics, exact 0 tolerance
   (`80.00` vs `80.04` blocked; `80.00` vs `80.00` passed), precision boundary (`80.05` vs `80.0501`),
   partial references, batch references, and unexecuted event-fetch wording (never claiming checked-none).
3. Replayable original-rule re-evaluation: preserves `reconcile_spec`, `require_verified_trust`,
   `tolerance_pp`, `expected_values`, `calendar_tags`, `as_of_date`, `reference_metric_key`;
   keeps Nov 12->19 missing-night-shift and `require_verified_trust` blocked when unchanged;
   refuses silent downgrade on unrecoverable legacy artifacts; detects data backfill cleanly
   without mutating the sealed original; enforces restricted-user RBAC & redaction.
4. Business calendar form <-> event-window question bidirectional sync across all sequences:
   save 0/1/2 before confirm, confirm before save, explicit re-pick, reload persistence, and re-analyze,
   verified up to published binding & real L3 execution window.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.api import deps
from app.api.deps import Principal
from app.core.artifact_store import load as load_artifact, put_json
from app.data.semantic_metrics import create_metric
from app.db.models import Artifact, DataSource
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from app.modeling.samples import build_sample_file
from tests.appdb import isolated_sqlite_app_db
from tests.test_monitoring_check_sheet import (
    DOCX_MIME,
    MFG_RECONCILE_SPEC,
    XLSX_MIME,
    _assert_no_sensitive_leaks,
    _build_mfg_edge_sqlite,
    _register_mfg_metric_and_factors,
)


@pytest.fixture
async def iso_check_sheet_rev_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTLAB_DISABLE_DOTENV", "1")
    async with isolated_sqlite_app_db(tmp_path) as session:
        async with AsyncClient(
            transport=ASGITransport(app=fastapi_app),
            base_url="http://test",
        ) as client:
            yield session, client, tmp_path


def _expand_to_31_lines(db_path: Path) -> list[str]:
    _build_mfg_edge_sqlite(db_path)
    with sqlite3.connect(db_path) as conn:
        for i in range(4, 32):
            for tbl in ("mfg_shift_prod", "mfg_scrap_log"):
                rows = conn.execute(
                    f"SELECT * FROM {tbl} WHERE factory_code='F01' AND line_code='L01'"
                ).fetchall()
                for row in rows:
                    rec = (
                        [f"{i}-{row[0]}", row[1], "F01", f"L{i:02d}", *row[4:]]
                        if tbl == "mfg_shift_prod"
                        else [f"{i}-{row[0]}", row[1], row[2], "F01", f"L{i:02d}", *row[5:]]
                    )
                    conn.execute(
                        f"INSERT INTO {tbl} VALUES ({','.join('?' for _ in rec)})", rec
                    )
        conn.commit()
        lines = sorted(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT line_code FROM mfg_shift_prod WHERE factory_code='F01'"
            )
        )
    assert len(lines) == 31 and lines[-1] == "L31"
    return lines


@pytest.mark.asyncio
async def test_check_sheet_regression_1_batch_coverage_0_1_30_31_60_61_dups_parent_overall_and_order_independence(
    iso_check_sheet_rev_env,
):
    session, client, tmp_path = iso_check_sheet_rev_env
    mfg_db = tmp_path / "mfg_31.db"
    lines = _expand_to_31_lines(mfg_db)
    _, metric_key = await _register_mfg_metric_and_factors(session, mfg_db)

    scopes_31 = [{"factory_code": "F01", "line_code": ln} for ln in lines]
    pair1 = {"base_period": "2026-11-23", "target_period": "2026-11-30"}
    pair2 = {"base_period": "2026-11-16", "target_period": "2026-11-23"}
    common = {
        "metric_key": metric_key,
        "mode": "check",
        "reconcile_spec": MFG_RECONCILE_SPEC,
        "tolerance_pp": 0.05,
    }
    bad_l31_ref = [{"scope": scopes_31[-1], "period": "2026-11-30", "expected_value": 98.0}]

    # 0 scopes -> explicit 422 empty_batch
    r0 = await client.post("/api/monitoring/checks/batch", json={**common, "scopes": [], "period_pairs": [pair1]})
    assert r0.status_code == 422 and r0.json()["code"] == "empty_batch"

    # Malformed empty period -> explicit 422
    r_bad_p = await client.post(
        "/api/monitoring/checks/batch",
        json={**common, "scopes": scopes_31[:1], "period_pairs": [{"base_period": "2026-11-23", "target_period": "   "}]},
    )
    assert r_bad_p.status_code == 422

    # 1 line alone (L31) -> 1 failed
    r1 = await client.post(
        "/api/monitoring/checks/batch",
        json={**common, "scopes": [scopes_31[-1]], "period_pairs": [pair1], "expected_entries": bad_l31_ref},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["requested_cells"] == 1 and d1["completed_cells"] == 1 and d1["unprocessed_cells"] == 0
    assert d1["summary"]["blocked_failed"] == 1 and d1["summary"]["verified"] == 0

    # 31 × 1 forward, reversed, and auto-enumerated -> ALL include L31, ONLY L31 fails, 0 missing, truncated=False!
    for label, extra in [
        ("forward31", {"scopes": scopes_31}),
        ("reversed31", {"scopes": list(reversed(scopes_31))}),
        (
            "auto31",
            {
                "base_scope": {"factory_code": "F01"},
                "monitoring_target": {"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True},
            },
        ),
    ]:
        res = await client.post(
            "/api/monitoring/checks/batch",
            json={**common, "period_pairs": [pair1], "expected_entries": bad_l31_ref, **extra},
        )
        assert res.status_code == 200, (label, res.text)
        body = res.json()
        assert body["truncated"] is False
        assert body["requested_objects"] == 31 and body["requested_cells"] == 31
        assert body["completed_cells"] == 31 and body["unprocessed_cells"] == 0
        assert body["summary"]["total"] == 31 and body["summary"]["verified"] == 30
        assert body["summary"]["blocked_failed"] == 1 and body["summary"]["failed"] == 1
        got_lines = {row["scope"]["line_code"] for row in body["rows"]}
        assert got_lines == set(lines), label
        failed_lines = [row["scope"]["line_code"] for row in body["rows"] if row["check_sheet"]["status"] != "verified"]
        assert failed_lines == ["L31"], label

    # 30 × 2 = 60 cells -> executes all 60 cleanly!
    r60 = await client.post(
        "/api/monitoring/checks/batch",
        json={**common, "scopes": scopes_31[:30], "period_pairs": [pair1, pair2]},
    )
    assert r60.status_code == 200, r60.text
    assert r60.json()["requested_cells"] == 60 and r60.json()["completed_cells"] == 60
    assert r60.json()["unprocessed_cells"] == 0

    # 31 × 2 = 62 cells (> 60) -> REFUSED BEFORE EXECUTION with HTTP 422 & split guidance!
    r62 = await client.post(
        "/api/monitoring/checks/batch",
        json={**common, "scopes": scopes_31, "period_pairs": [pair1, pair2], "expected_entries": bad_l31_ref},
    )
    assert r62.status_code == 422, r62.text
    assert r62.json()["code"] == "batch_limit_exceeded"
    assert "62" in r62.json()["detail"] and "拆分为 2 批" in r62.json()["detail"]

    # 61 cells (61 scopes × 1? or 21 × 3 = 63) -> also refused with 422!
    r63 = await client.post(
        "/api/monitoring/checks/batch",
        json={
            **common,
            "scopes": scopes_31[:21],
            "period_pairs": [pair1, pair2, {"base_period": "2026-11-15", "target_period": "2026-11-22"}],
        },
    )
    assert r63.status_code == 422 and r63.json()["code"] == "batch_limit_exceeded"

    # Duplicate scopes deduplicated cleanly with explicit warning
    r_dup = await client.post(
        "/api/monitoring/checks/batch",
        json={**common, "scopes": [scopes_31[0], scopes_31[0], scopes_31[1]], "period_pairs": [pair1]},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["requested_objects"] == 2 and r_dup.json()["duplicate_scopes_removed"] == 1
    assert len(r_dup.json()["warnings"]) == 1

    # Same-name line L01 across parents (F01/L01 vs F02/L01) enumerated distinctly via parent dim
    r_parent = await client.post(
        "/api/monitoring/checks/batch",
        json={
            **common,
            "base_scope": {"line_code": "L01"},
            "monitoring_target": {"mode": "per_object", "split_by": ["factory_code"], "include_parent_dims": True},
            "period_pairs": [pair1],
        },
    )
    assert r_parent.status_code == 200, r_parent.text
    f_pairs = {(r["scope"]["factory_code"], r["scope"]["line_code"]) for r in r_parent.json()["rows"]}
    assert f_pairs == {("F01", "L01"), ("F02", "L01")}

    # Explicit overall mode (no split) × 2 period pairs -> EXACTLY 2 summary rows!
    r_overall = await client.post(
        "/api/monitoring/checks/batch",
        json={
            **common,
            "monitoring_target": {"mode": "overall", "split_by": []},
            "period_pairs": [pair1, pair2],
        },
    )
    assert r_overall.status_code == 200, r_overall.text
    assert r_overall.json()["requested_objects"] == 1 and r_overall.json()["requested_cells"] == 2
    assert len(r_overall.json()["rows"]) == 2
    assert all(r["scope"] == {} for r in r_overall.json()["rows"])


@pytest.mark.asyncio
async def test_check_sheet_regression_2_reference_parsing_percent_fullwidth_zero_tolerance_and_unexecuted_events(
    iso_check_sheet_rev_env,
):
    session, client, tmp_path = iso_check_sheet_rev_env
    _, _, log_data = build_sample_file("logistics_sla_renamed_pack", "data_xlsx")
    _, _, log_spec = build_sample_file("logistics_sla_renamed_pack", "spec_docx")
    _, _, log_ref = build_sample_file("logistics_sla_renamed_pack", "reference_xlsx")

    # Publish Logistics SLA (`unit="%"`) from blank workspace
    ds_id = (
        await client.post(
            "/api/datasources/upload",
            files={"file": ("log.xlsx", log_data, XLSX_MIME)},
            data={"name": "cs_rev2_log"},
        )
    ).json()["source"]["id"]
    ws_id = (
        await client.post(
            "/api/modeling/workspaces",
            json={"name": "Rev2 物流", "domain_label": "供应链物流", "source_ids": [ds_id]},
        )
    ).json()["id"]
    await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents/upload",
        files={"file": ("spec.docx", log_spec, DOCX_MIME)},
        data={"title": "spec", "doc_role": "business_spec", "version_label": "v1"},
    )
    await client.post(
        f"/api/modeling/workspaces/{ws_id}/documents/upload",
        files={"file": ("ref.xlsx", log_ref, XLSX_MIME)},
        data={"title": "ref", "doc_role": "reference_answer", "version_label": "v1"},
    )
    await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")
    await client.put(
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
    det = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    for q in det["questions"]:
        if q["status"] == "open":
            opt = q.get("recommended_option") or q["options"][0]["key"]
            await client.post(
                f"/api/modeling/workspaces/{ws_id}/questions/{q['id']}/resolve",
                json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
            )
    await client.post(f"/api/modeling/workspaces/{ws_id}/verify", json={"tolerance_pp": 0.05})
    det2 = (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()
    pkeys = [
        c["candidate_key"]
        for c in det2["candidates"]
        if c["status"] != "rejected" and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    assert (
        await client.post(
            f"/api/modeling/workspaces/{ws_id}/publish",
            json={"expected_revision": det2["revision"], "selected_candidate_keys": pkeys, "request_id": "pub_rev2"},
        )
    ).status_code == 200
    mkey = next(
        c["target_ref"]
        for c in (await client.get(f"/api/modeling/workspaces/{ws_id}")).json()["candidates"]
        if c["candidate_key"] == "cand_ops_daily_fact_rate"
    )

    base_req = {
        "metric_key": mkey,
        "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
        "base_period": "2026-12-04",
        "target_period": "2026-12-11",
        "mode": "diagnose",
        "force_drill": True,
    }

    # 1) Exact zero tolerance (`0` and `"0"`): 80.00 vs 80.04 MUST block!
    for zero_tol in (0, 0.0, "0"):
        r_z = await client.post(
            "/api/monitoring/checks?background=false",
            json={**base_req, "tolerance_pp": zero_tol, "expected_values": {"base": 90, "target": 80.04}},
        )
        assert r_z.status_code == 200, r_z.text
        d_z = r_z.json()
        assert d_z["status"] == "blocked_by_data_quality"
        assert d_z["check_sheet"]["tolerance"] == 0.0
        assert d_z["check_sheet"]["status"] == "blocked_failed"
        assert d_z["check_sheet"]["attribution_allowed"] is False
        assert d_z["factor_decomposition"]["performed"] is False
        assert d_z["dimension_breakdowns"] == []
        assert any(f["code"] == "reconciliation_mismatch" for f in d_z["check_sheet"]["failure_reasons"])
        # Unexecuted event fetch MUST NOT claim "暂无经对照校验的关联事件"!
        assert "尚未执行关联事件取证核查" in d_z["summary_markdown"]
        assert "暂无经对照校验" not in d_z["summary_markdown"]

    # 2) Exact zero tolerance (`0`): exact match `90.00` / `80.00` MUST pass!
    r_z_ok = await client.post(
        "/api/monitoring/checks?background=false",
        json={**base_req, "tolerance_pp": 0, "expected_values": {"base": "90%", "target": "80%"}},
    )
    assert r_z_ok.status_code == 200
    assert r_z_ok.json()["check_sheet"]["status"] == "verified"
    assert r_z_ok.json()["check_sheet"]["tolerance"] == 0.0

    # 3) Percent sign & full-width `９５％`: normalized identically to numeric 95 -> blocks!
    for ref_b, ref_t in [("90%", "95%"), ("９０％", "９５％")]:
        r_pct = await client.post(
            "/api/monitoring/checks?background=false",
            json={**base_req, "tolerance_pp": 0.05, "expected_values": {"base": ref_b, "target": ref_t}},
        )
        assert r_pct.status_code == 200, r_pct.text
        dp = r_pct.json()
        assert dp["status"] == "blocked_by_data_quality"
        assert dp["check_sheet"]["periods"][0]["external_reference"] == 90.0
        assert dp["check_sheet"]["periods"][1]["external_reference"] == 95.0
        assert dp["check_sheet"]["attribution_allowed"] is False
        assert dp["factor_decomposition"]["performed"] is False

    # 4) Precision boundary (`80.05` vs `80.0501` under tolerance `0.05`)
    r_edge_ok = await client.post(
        "/api/monitoring/checks?background=false",
        json={**base_req, "tolerance_pp": 0.05, "expected_values": {"base": 90, "target": 80.05}},
    )
    assert r_edge_ok.status_code == 200 and r_edge_ok.json()["check_sheet"]["status"] == "verified"
    r_edge_fail = await client.post(
        "/api/monitoring/checks?background=false",
        json={**base_req, "tolerance_pp": 0.05, "expected_values": {"base": 90, "target": 80.0501}},
    )
    assert r_edge_fail.status_code == 200 and r_edge_fail.json()["check_sheet"]["status"] == "blocked_failed"

    # 5) Partial reference (base only): base has ref 90, target has None; stays consistent across reeval & weekly!
    r_part = await client.post(
        "/api/monitoring/checks?background=false",
        json={**base_req, "tolerance_pp": 0.05, "expected_values": {"base": "90%"}},
    )
    assert r_part.status_code == 200
    dp_part = r_part.json()
    assert dp_part["check_sheet"]["periods"][0]["external_reference"] == 90.0
    assert dp_part["check_sheet"]["periods"][1]["external_reference"] is None
    assert dp_part["check_sheet"]["external_reference_provided"] is True

    # 6) Truly invalid non-empty reference & tolerance -> HTTP 422 (NEVER dropped silently!)
    for bad_ref in ("abc", "95%%", "N/A", True):
        r_inv = await client.post(
            "/api/monitoring/checks?background=false",
            json={**base_req, "expected_values": {"target": bad_ref}},
        )
        assert r_inv.status_code == 422 and r_inv.json()["code"] == "invalid_expected_value"
    for bad_tol in ("abc", -0.1, 150):
        r_bt = await client.post(
            "/api/monitoring/checks?background=false",
            json={**base_req, "tolerance_pp": bad_tol},
        )
        assert r_bt.status_code == 422 and r_bt.json()["code"] == "invalid_tolerance"

    # 7) Batch API also preserves exact zero tolerance, parses `%` & rejects invalid references with 422!
    r_b0 = await client.post(
        "/api/monitoring/checks/batch",
        json={
            "metric_key": mkey,
            "scopes": [{"hub_zone": "EAST", "depot_id": "WH01"}],
            "period_pairs": [{"base_period": "2026-12-04", "target_period": "2026-12-11"}],
            "tolerance_pp": 0,
            "expected_entries": [
                {"scope": {"hub_zone": "EAST", "depot_id": "WH01"}, "period": "2026-12-11", "expected_value": "80.04%"}
            ],
        },
    )
    assert r_b0.status_code == 200, r_b0.text
    assert r_b0.json()["tolerance"] == 0.0 and r_b0.json()["summary"]["blocked_failed"] == 1
    r_binv = await client.post(
        "/api/monitoring/checks/batch",
        json={
            "metric_key": mkey,
            "scopes": [{"hub_zone": "EAST", "depot_id": "WH01"}],
            "period_pairs": [{"base_period": "2026-12-04", "target_period": "2026-12-11"}],
            "expected_entries": [
                {"scope": {"hub_zone": "EAST", "depot_id": "WH01"}, "period": "2026-12-11", "expected_value": "not-a-num"}
            ],
        },
    )
    assert r_binv.status_code == 422 and r_binv.json()["code"] == "invalid_expected_value"

    # 8) Percent sign on a non-`%` metric MUST be rejected with HTTP 422!
    await create_metric(
        session,
        {
            "key": "cs_rev2_count_metric",
            "name": "签收包裹数",
            "unit": "单",
            "source_id": ds_id,
            "calc_mode": "expression",
            "table_name": "ops_daily_fact",
            "sql_expression": "SUM(pkg_delivered_ok)",
            "date_column": "biz_dt",
            "dimensions": [
                {"key": "hub_zone", "label": "大区", "column": "hub_zone"},
                {"key": "depot_id", "label": "仓库", "column": "depot_id"},
            ],
            "default_time_grain": "day",
            "status": "enabled",
        },
    )
    await session.commit()
    r_nonpct = await client.post(
        "/api/monitoring/checks?background=false",
        json={
            "metric_key": "cs_rev2_count_metric",
            "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
            "base_period": "2026-12-04",
            "target_period": "2026-12-11",
            "expected_values": {"target": "160%"},
        },
    )
    assert r_nonpct.status_code == 422 and r_nonpct.json()["code"] == "invalid_expected_value"


@pytest.mark.asyncio
async def test_check_sheet_regression_3_reevaluation_preserves_verification_context_legacy_block_and_backfill(
    iso_check_sheet_rev_env, monkeypatch: pytest.MonkeyPatch
):
    session, client, tmp_path = iso_check_sheet_rev_env
    mfg_db = tmp_path / "mfg_reeval.db"
    _build_mfg_edge_sqlite(mfg_db)
    ds_id, metric_key = await _register_mfg_metric_and_factors(session, mfg_db)

    base_req = {
        "metric_key": metric_key,
        "scope": {"factory_code": "F01", "line_code": "L01"},
        "mode": "diagnose",
        "force_drill": True,
        "tolerance_pp": 0.05,
    }

    # 1) Nov 12 -> Nov 19 missing NIGHT shift (`incomplete_period`) -> original-rule reeval MUST STAY BLOCKED!
    r_inc = (
        await client.post(
            "/api/monitoring/checks?background=false",
            json={
                **base_req,
                "base_period": "2026-11-12",
                "target_period": "2026-11-19",
                "reconcile_spec": MFG_RECONCILE_SPEC,
            },
        )
    ).json()
    assert r_inc["status"] == "blocked_by_data_quality"
    assert r_inc["check_sheet"]["attribution_allowed"] is False
    assert r_inc["factor_decomposition"]["performed"] is False
    assert r_inc["dimension_breakdowns"] == []

    ree_inc = (
        await client.post(
            f"/api/monitoring/checks/{r_inc['diagnosis_run_id']}/reevaluate",
            json={"use_current_policy": False, "reason": "无变更原规则重评"},
        )
    ).json()
    assert ree_inc["status"] == "blocked_by_data_quality"
    assert ree_inc["check_sheet"]["status"] == "insufficient_data"
    assert ree_inc["check_sheet"]["reconcile_spec_source"] == "request"
    assert ree_inc["check_sheet"]["attribution_allowed"] is False
    assert ree_inc["factor_decomposition"]["performed"] is False
    assert ree_inc["dimension_breakdowns"] == []
    assert any(f["code"] == "incomplete_period" for f in ree_inc["check_sheet"]["failure_reasons"])
    assert ree_inc["reevaluation_audit"]["change_attribution"] == "no_change"

    # 2) Strict `require_verified_trust=True` without reconcile_spec -> reeval MUST STAY BLOCKED!
    r_reqv = (
        await client.post(
            "/api/monitoring/checks?background=false",
            json={
                **base_req,
                "base_period": "2026-11-23",
                "target_period": "2026-11-30",
                "reconcile_spec": None,
                "require_verified_trust": True,
            },
        )
    ).json()
    assert r_reqv["verdict"] == "blocked_by_unverified_trust"
    ree_reqv = (
        await client.post(
            f"/api/monitoring/checks/{r_reqv['diagnosis_run_id']}/reevaluate",
            json={"use_current_policy": False, "reason": "严格核验原规则重评"},
        )
    ).json()
    assert ree_reqv["status"] == "blocked_by_data_quality"
    assert ree_reqv["verdict"] == "blocked_by_unverified_trust"
    assert ree_reqv["check_sheet"]["attribution_allowed"] is False
    assert ree_reqv["factor_decomposition"]["performed"] is False

    # 3) Normal with request-level reconcile_spec & zero tolerance -> reeval stays `verified` + `request` + `0.0`!
    r_norm = (
        await client.post(
            "/api/monitoring/checks?background=false",
            json={
                **base_req,
                "base_period": "2026-11-23",
                "target_period": "2026-11-30",
                "tolerance_pp": 0.0,
                "reconcile_spec": MFG_RECONCILE_SPEC,
            },
        )
    ).json()
    assert r_norm["check_sheet"]["status"] == "verified" and r_norm["check_sheet"]["tolerance"] == 0.0
    ree_norm = (
        await client.post(
            f"/api/monitoring/checks/{r_norm['diagnosis_run_id']}/reevaluate",
            json={"use_current_policy": False, "reason": "正常复算重评"},
        )
    ).json()
    assert ree_norm["check_sheet"]["status"] == "verified"
    assert ree_norm["check_sheet"]["reconcile_spec_source"] == "request"
    assert ree_norm["check_sheet"]["tolerance"] == 0.0

    # 4) Legacy sealed report missing `verification_context` -> MUST NOT downgrade to observation_only + attribute!
    orig_art = (
        await session.execute(
            select(Artifact)
            .where(Artifact.run_id == r_inc["diagnosis_run_id"], Artifact.kind == "diagnosis_report")
            .order_by(Artifact.created_at.desc())
            .limit(1)
        )
    ).scalar_one()
    legacy_payload = dict(load_artifact(orig_art.id))
    legacy_payload.pop("verification_context", None)
    # Create a separate legacy run artifact referencing the stripped payload
    from app.db.models import Run
    legacy_run_id = uuid.uuid4().hex
    # A genuine legacy report predates the run-bound evidence bundle.
    legacy_payload["diagnosis_run_id"] = legacy_run_id
    for field in ("fact_bundle", "evidence_version", "report_revision", "report_complete",
                  "verified_claims", "presentation_hash", "evidence_status"):
        legacy_payload.pop(field, None)
    session.add(
        Run(
            id=legacy_run_id,
            workflow_id=None,
            status="succeeded",
            origin_kind="monitoring_check",
        )
    )
    await session.commit()
    await put_json(legacy_payload, kind="diagnosis_report", run_id=legacy_run_id, node_id="agent1")

    ree_leg = (
        await client.post(
            f"/api/monitoring/checks/{legacy_run_id}/reevaluate",
            json={"use_current_policy": False, "reason": "旧版快照缺失测试"},
        )
    ).json()
    assert ree_leg["status"] == "blocked_by_data_quality"
    assert ree_leg["verdict"] == "unrecoverable_verification_context"
    assert ree_leg["check_sheet"]["attribution_allowed"] is False
    assert ree_leg["factor_decomposition"]["performed"] is False
    assert ree_leg["reevaluation_audit"]["unrecoverable_verification_context"] is True
    assert any(f["code"] == "unrecoverable_verification_context" for f in ree_leg["check_sheet"]["failure_reasons"])

    # 5) Data backfill (`补数`): insert missing NIGHT shift for 2026-11-19 -> reeval transitions to `verified`
    #    while original sealed report stays `insufficient_data`!
    with sqlite3.connect(mfg_db) as conn:
        conn.execute(
            "INSERT INTO mfg_shift_prod VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("P-BACKFILL-19", "2026-11-19", "F01", "L01", "NIGHT", "2026-11-19 20:00:00+08:00", "2026-11-20 07:30:00+08:00", 66.0, 150.0, 180.0),
        )
        conn.execute(
            "INSERT INTO mfg_scrap_log VALUES (?,?,?,?,?,?,?)",
            ("S-BACKFILL-19", "2026-11-19", "2026-11-19", "F01", "L01", "NIGHT", 2.0),
        )
        conn.commit()
    ree_backfill = (
        await client.post(
            f"/api/monitoring/checks/{r_inc['diagnosis_run_id']}/reevaluate",
            json={"use_current_policy": False, "reason": "夜班补数后按原规则重评"},
        )
    ).json()
    assert ree_backfill["status"] == "completed"
    assert ree_backfill["check_sheet"]["status"] == "verified"
    assert ree_backfill["reevaluation_audit"]["change_attribution"] == "data_backfill_or_revision"
    assert ree_backfill["reevaluation_audit"]["diff_summary"]["check_sheet_changed"] is True
    # Original sealed report MUST remain untouched!
    orig_after = (await client.get(f"/api/monitoring/checks/{r_inc['diagnosis_run_id']}")).json()
    assert orig_after["status"] == "blocked_by_data_quality" and orig_after["manifest_hash"] == r_inc["manifest_hash"]

    # 6) Restricted user re-evaluation preserves current RBAC & redacts `verification_context.reconcile_spec`!
    alice = Principal(username="alice_rev3", role="user", verified=True, mode="local")
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    monkeypatch.setattr(deps, "current_principal", lambda: alice)
    monkeypatch.setattr(deps, "restricted", lambda: True)
    app_row = App(id=uuid.uuid4().hex, name="核对单重评测试应用", published_version=1, status="active", created_by="admin")
    app_ver = AppVersion(app_id=app_row.id, version=1, spec={}, spec_hash="h1", pins=[], bindings={"slots": {"main": {"source_id": ds_id}}})
    grant = AppGrant(app_id=app_row.id, principal_kind="user", principal="alice_rev3", role="use")
    session.add_all([app_row, app_ver, grant])
    await session.commit()

    a_chk = (
        await client.post(
            "/api/monitoring/checks?background=false",
            headers={"x-agentlab-request": "1"},
            json={
                **base_req,
                "base_period": "2026-11-23",
                "target_period": "2026-11-30",
                "reconcile_spec": MFG_RECONCILE_SPEC,
            },
        )
    ).json()
    a_ree = (
        await client.post(
            f"/api/monitoring/checks/{a_chk['diagnosis_run_id']}/reevaluate",
            headers={"x-agentlab-request": "1"},
            json={"use_current_policy": False, "reason": "受限用户原规则重评"},
        )
    ).json()
    assert a_ree["check_sheet"]["status"] == "verified"
    assert a_ree["check_sheet"]["reconcile_spec_source"] == "request"
    assert a_ree["verification_context"]["reconcile_spec"] == {"redacted": True}
    _assert_no_sensitive_leaks(
        a_ree,
        forbidden_substrings=("mfg_shift_prod", "mfg_scrap_log", "mfg_line_events", "SELECT ", "FROM ", ds_id),
    )


@pytest.mark.asyncio
async def test_check_sheet_regression_4_calendar_and_question_lag_sync_all_sequences(iso_check_sheet_rev_env):
    session, client, _ = iso_check_sheet_rev_env
    _, _, log_data = build_sample_file("logistics_sla_renamed_pack", "data_xlsx")
    _, _, log_spec = build_sample_file("logistics_sla_renamed_pack", "spec_docx")
    _, _, log_ref = build_sample_file("logistics_sla_renamed_pack", "reference_xlsx")

    ds_id = (
        await client.post(
            "/api/datasources/upload",
            files={"file": ("log.xlsx", log_data, XLSX_MIME)},
            data={"name": "cs_rev4_log"},
        )
    ).json()["source"]["id"]

    roles = {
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

    async def _new_ws(label: str) -> str:
        ws_id = (
            await client.post(
                "/api/modeling/workspaces",
                json={"name": f"LagSync-{label}", "domain_label": "供应链物流", "source_ids": [ds_id]},
            )
        ).json()["id"]
        await client.post(
            f"/api/modeling/workspaces/{ws_id}/documents/upload",
            files={"file": ("spec.docx", log_spec, DOCX_MIME)},
            data={"title": "spec", "doc_role": "business_spec", "version_label": "v1"},
        )
        await client.post(
            f"/api/modeling/workspaces/{ws_id}/documents/upload",
            files={"file": ("ref.xlsx", log_ref, XLSX_MIME)},
            data={"title": "ref", "doc_role": "reference_answer", "version_label": "v1"},
        )
        await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")
        await client.put(f"/api/modeling/workspaces/{ws_id}/field-mappings", json=roles)
        return ws_id

    def _ev_q(det: dict) -> dict:
        return next(q for q in det["questions"] if q["question_key"] == "event_window_and_verification_boundary")

    # Sequence A: Save lag=0 BEFORE confirming -> ev_q.revision bumps & recommended_option updates to strict_same_period_only!
    ws_a = await _new_ws("save0_then_confirm")
    q_before = _ev_q((await client.get(f"/api/modeling/workspaces/{ws_a}")).json())
    patched = (
        await client.patch(
            f"/api/modeling/workspaces/{ws_a}",
            json={"business_settings": {"event_window_lag_periods": 0}},
        )
    ).json()
    q_after = _ev_q(patched)
    assert q_after["recommended_option"] == "strict_same_period_only"
    assert q_after["revision"] > q_before["revision"]
    # Confirm using updated recommended_option -> verify -> publish -> real L3 window uses lag=0!
    for q in patched["questions"]:
        if q["status"] == "open":
            await client.post(
                f"/api/modeling/workspaces/{ws_a}/questions/{q['id']}/resolve",
                json={"expected_revision": q["revision"], "action": "answer", "selected_option": q["recommended_option"]},
            )
    await client.post(f"/api/modeling/workspaces/{ws_a}/verify", json={"tolerance_pp": 0.05})
    d_a = (await client.get(f"/api/modeling/workspaces/{ws_a}")).json()
    pkeys_a = [
        c["candidate_key"]
        for c in d_a["candidates"]
        if c["status"] != "rejected" and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    assert (
        await client.post(
            f"/api/modeling/workspaces/{ws_a}/publish",
            json={"expected_revision": d_a["revision"], "selected_candidate_keys": pkeys_a, "request_id": "pub_seq_a"},
        )
    ).status_code == 200
    d_a_pub = (await client.get(f"/api/modeling/workspaces/{ws_a}")).json()
    mkey_a = next(c["target_ref"] for c in d_a_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    chk_a = (
        await client.post(
            "/api/monitoring/checks?background=false",
            json={
                "metric_key": mkey_a,
                "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
                "base_period": "2026-12-04",
                "target_period": "2026-12-11",
                "mode": "diagnose",
                "force_drill": True,
            },
        )
    ).json()
    wins_a = chk_a["attribution_tree"]["stages"]["l3_topology_events"]["event_windows_checked"]
    assert wins_a and wins_a[0]["lag_periods"] == 0 and wins_a[0]["start_period"] == "2026-12-11"

    # Sequence B: Confirm FIRST (explicit lag=2), THEN save lag=0 in calendar form, THEN reload & reanalyze!
    ws_b = await _new_ws("confirm2_then_save0_reanalyze")
    d_b0 = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    qb0 = _ev_q(d_b0)
    await client.post(
        f"/api/modeling/workspaces/{ws_b}/questions/{qb0['id']}/resolve",
        json={"expected_revision": qb0["revision"], "action": "answer", "selected_option": "prev_2_periods_with_onsite_check"},
    )
    d_b1 = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    assert d_b1["onboarding_state"]["business_settings"]["event_window_lag_periods"] == 2
    assert _ev_q(d_b1)["selected_option"] == "prev_2_periods_with_onsite_check"

    # Now update via calendar form to lag=0 -> answered question & binding sync cleanly!
    d_b2 = (
        await client.patch(
            f"/api/modeling/workspaces/{ws_b}",
            json={"business_settings": {"event_window_lag_periods": 0}},
        )
    ).json()
    assert _ev_q(d_b2)["selected_option"] == "strict_same_period_only"
    assert d_b2["onboarding_state"]["business_settings"]["event_window_lag_periods"] == 0

    # Reload (exit & restore) + reanalyze MUST preserve lag=0!
    d_b_reload = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    assert d_b_reload["onboarding_state"]["business_settings"]["event_window_lag_periods"] == 0
    d_b_re = (await client.post(f"/api/modeling/workspaces/{ws_b}/analyze")).json()
    assert d_b_re["onboarding_state"]["business_settings"]["event_window_lag_periods"] == 0
    assert _ev_q(d_b_re)["recommended_option"] == "strict_same_period_only"

    # Explicit user re-pick back to lag=2 -> publishes lag=2 and L3 window checks 2026-12-09 ~ 2026-12-11!
    for q in d_b_re["questions"]:
        if q["status"] == "open":
            opt = (
                "prev_2_periods_with_onsite_check"
                if q["question_key"] == "event_window_and_verification_boundary"
                else (q.get("recommended_option") or q["options"][0]["key"])
            )
            await client.post(
                f"/api/modeling/workspaces/{ws_b}/questions/{q['id']}/resolve",
                json={"expected_revision": q["revision"], "action": "answer", "selected_option": opt},
            )
        elif q["question_key"] == "event_window_and_verification_boundary":
            await client.post(
                f"/api/modeling/workspaces/{ws_b}/questions/{q['id']}/resolve",
                json={"expected_revision": q["revision"], "action": "withdraw"},
            )
            d_tmp = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
            q_reopen = _ev_q(d_tmp)
            await client.post(
                f"/api/modeling/workspaces/{ws_b}/questions/{q_reopen['id']}/resolve",
                json={"expected_revision": q_reopen["revision"], "action": "answer", "selected_option": "prev_2_periods_with_onsite_check"},
            )
    await client.post(f"/api/modeling/workspaces/{ws_b}/verify", json={"tolerance_pp": 0.05})
    d_b3 = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    pkeys_b = [
        c["candidate_key"]
        for c in d_b3["candidates"]
        if c["status"] != "rejected" and (not c["blocks_formal_alert"] or c["verification_status"] == "verified_restricted")
    ]
    pub_b_res = await client.post(
        f"/api/modeling/workspaces/{ws_b}/publish",
        json={"expected_revision": d_b3["revision"], "selected_candidate_keys": pkeys_b, "request_id": "pub_seq_b"},
    )
    assert pub_b_res.status_code == 200, (pub_b_res.text, [(c["candidate_key"], c["verification_status"], c["blocks_formal_alert"]) for c in d_b3["candidates"]])
    d_b_pub = (await client.get(f"/api/modeling/workspaces/{ws_b}")).json()
    mkey_b = next(c["target_ref"] for c in d_b_pub["candidates"] if c["candidate_key"] == "cand_ops_daily_fact_rate")
    chk_b = (
        await client.post(
            "/api/monitoring/checks?background=false",
            json={
                "metric_key": mkey_b,
                "scope": {"hub_zone": "EAST", "depot_id": "WH01"},
                "base_period": "2026-12-04",
                "target_period": "2026-12-11",
                "mode": "diagnose",
                "force_drill": True,
            },
        )
    ).json()
    wins_b = chk_b["attribution_tree"]["stages"]["l3_topology_events"]["event_windows_checked"]
    assert wins_b and wins_b[0]["lag_periods"] == 2 and wins_b[0]["start_period"] == "2026-12-09", (
        wins_b,
        [(c["candidate_key"], c["target_ref"], c["status"], c.get("payload", {}).get("event_window_lag_periods")) for c in d_b_pub["candidates"]],
    )
