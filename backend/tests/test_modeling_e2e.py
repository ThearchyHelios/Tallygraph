"""Executable Acceptance Suite (B01–B08 + SQLite/PostgreSQL DDL portability).

Covers every acceptance item in the modeling & maintenance acceptance criteria:
- B01: Multi-doc conflict -> business confirmation -> local recompute -> reload persistence -> dedup -> withdraw -> safe free-text routing to tech_builder.
- B02: RBAC strict role isolation (`user` hides `technical`, 403 on publish/rollback/technical edit/demo seed, 403 on unauthorized datasource).
- B03: Legacy buggy TEEP (`72.22% -> 34.72% -> 27.78%`) vs Candidate v2 (`72.22%`) side-by-side trial against independent reference answer; failed critical metric sets `blocks_formal_alert=True` and blocks publish/formal watch.
- B04: Multi-object per-line monitoring (`overall` vs `per_object` vs `both`), same-name object disambiguation across factories (`F01/L01` vs `F02/L01`), missing row (`missing_data`), new object policy, immediate permission revocation.
- B05: CJK-adjacent NL parsing (`每天检查F01工厂L01产线的TEEP`), invalid/nonexistent scope rejected (422), zero fake `100x` enrichment lift when control cohort is `0/0` or `0/N`.
- B06: v2 spec 3-way B/L/R diff protecting local approved overrides, old watches keep running untouched, CAS 409 conflict, mid-publish simulated failure full rollback (zero partial/duplicate live records), idempotent `request_id`, selective watch migration & safe snapshot rollback.
- B07: New business object (`L05`) & unknown event code (`NEW_SENSOR_DRIFT`) discovery, reject memory suppressing repeat prompt, read-only human review case memory wired into subsequent diagnosis without mutating current verdict/formulas.
- B08: Order Fulfillment SLA cross-industry modeling + per-warehouse monitoring reuse on the exact same engine + SQLite & PostgreSQL DDL compilation check for all 5 modeling tables.
"""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
from pathlib import Path
import sqlite3
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite as sqlite_dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from app.api import deps
from app.api.deps import Principal, reset_principal, set_principal
from app.core.config import settings
from app.data.entities import create_entity, get_entity, update_entity
from app.data.semantic_metrics import create_metric, get_metric
from app.db.base import Base, SessionLocal, engine as app_engine, get_session, new_id, utcnow
from app.db.models import DataSource
from app.db.models_modeling import (
    ModelingCandidate,
    ModelingPublishSnapshot,
    ModelingQuestion,
    ModelingSourceDoc,
    ModelingWorkspace,
)
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricWatch, MetricWatchVersion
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
    retrieve_review_case_memory,
    scan_maintenance_drift,
)
from app.modeling.publisher import (
    create_watch_draft_from_modeling,
    preview_publish_impact,
    publish_workspace_candidates,
    rollback_publish_snapshot,
)
from app.modeling.questions import resolve_modeling_question
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.ai_runtime import parse_nl_watch_draft
from app.monitoring.demo import DEMO_SLA_SOURCE_NAME, DEMO_TEEP_SOURCE_NAME, init_isolated_demo_env
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import (
    MonitoringConflictError,
    MonitoringValidationError,
    create_watch,
    create_watch_version,
    transition_watch_state,
)
from app.monitoring.worker import execute_watch_check


@pytest.fixture
async def db_session(tmp_path: Path):
    """Per-test isolated SQLite app DB (zero `Base.metadata.drop_all` on shared engine)."""
    from tests.appdb import isolated_sqlite_app_db

    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


def _create_reconciliation_sqlite(tmp_path: Path) -> Path:
    """Create deterministic SQLite fixture reproducing legacy double-count + cross-period scrap bugs.

    On 2026-11-23 for F01/L01:
      - Day shift: good_racks=650, theory_racks_shift=900, day_total_theory=1800, scrap=20
      - Night shift: good_racks=650, theory_racks_shift=900, day_total_theory=1800, scrap=20
      - True TEEP = (650 + 650) / (900 + 900) = 1300 / 1800 = 72.22%
      - Legacy buggy SQL (SUM(day_total_theory) without dedup) = 1300 / 3600 = 36.11%,
        and with cross-period un-scoped scrap table (next day 2026-11-24 has 250 scrap) = (1300 - 250) / 3600 = 29.17%!
    Also injects 2026-11-24 so cross-period scrap pollution is observable!
    """
    db_path = tmp_path / "teep_reconcile.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE line_shift_prod (
            stat_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            object_id TEXT NOT NULL,
            shift_code TEXT NOT NULL,
            good_racks REAL NOT NULL,
            theory_racks_shift REAL NOT NULL,
            full_day_theory_racks REAL NOT NULL,
            planned_racks REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE scrap_log (
            scrap_date TEXT NOT NULL,
            prod_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            object_id TEXT NOT NULL,
            scrap_racks REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE line_events (
            event_date TEXT NOT NULL,
            factory_code TEXT NOT NULL,
            object_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            duration_min REAL NOT NULL
        )
        """
    )
    # 2026-11-23: F01/L01 has 2 shift rows (True TEEP = 1300/1800 = 72.22%)
    conn.executemany(
        "INSERT INTO line_shift_prod VALUES (?,?,?,?,?,?,?,?)",
        [
            ("2026-11-23", "F01", "L01", "DAY", 650.0, 900.0, 1800.0, 760.0),
            ("2026-11-23", "F01", "L01", "NIGHT", 650.0, 900.0, 1800.0, 760.0),
            ("2026-11-24", "F01", "L01", "DAY", 640.0, 900.0, 1800.0, 760.0),
            ("2026-11-24", "F01", "L01", "NIGHT", 660.0, 900.0, 1800.0, 760.0),
            ("2026-11-23", "F01", "L02", "DAY", 650.0, 900.0, 1800.0, 760.0),
            ("2026-11-23", "F01", "L02", "NIGHT", 650.0, 900.0, 1800.0, 760.0),
        ],
    )
    # Scrap table: 2026-11-23 has 0 scrap on prod_date 11-23, while 2026-11-24 has 250 scrap!
    conn.executemany(
        "INSERT INTO scrap_log VALUES (?,?,?,?,?)",
        [
            ("2026-11-24", "2026-11-24", "F01", "L01", 250.0),
        ],
    )
    conn.executemany(
        "INSERT INTO line_events VALUES (?,?,?,?,?)",
        [
            ("2026-11-23", "F01", "L01", "PLAN_SHIFT_CUT", 60.0),
        ],
    )
    conn.commit()
    conn.close()
    return db_path


async def _register_sqlite_ds(
    session: AsyncSession,
    *,
    name: str,
    db_path: Path,
) -> DataSource:
    ds = DataSource(
        id=new_id(),
        name=name,
        kind="sqlite",
        database=str(db_path),
        enabled=True,
    )
    session.add(ds)
    await session.commit()
    await session.refresh(ds)
    return ds


# ---------------------------------------------------------------------------
# B01: Multi-Doc Conflict, Confirmation, Local Recompute, Reload, Dedup, Withdraw & Custom Routing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b01_multidoc_conflict_confirmation_reload_dedup_withdraw_and_custom_routing(
    db_session: AsyncSession, tmp_path: Path
):
    await init_isolated_demo_env(db_session, actor="tester")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    ws = await create_workspace(
        db_session,
        name="B01 TEEP 多文档建模测试",
        domain_label="制造业产线",
        source_ids=[teep_ds.id],
        owner="biz_alice",
    )

    spec_v1 = (
        "# 生产部 TEEP 规范 v1\n"
        "1. 夜班跨零点归入开班日。\n"
        "2. 报废按生产发生日归属，严格限定统计期。\n"
        "3. 同一天白班与夜班多行记录必须按产线×日期×班次预聚合，禁止重复累计全天理论产能。\n"
    )
    conflict_doc = (
        "# 财务旧口径说明\n"
        "1. 夜班跨零点归入结束日（次日交班日）。\n"
        "2. 报废按财务登记日统一扣减。\n"
        "3. 直接求和全天理论产能。\n"
    )
    ref_tables = [
        {
            "sheet": "TEEP参考",
            "headers": ["metric_key", "period", "factory_code", "line_code", "expected_value"],
            "rows": [
                {"metric_key": "demo_mon_teep", "period": "2026-11-23", "factory_code": "F01", "line_code": "L01", "expected_value": 72.0},
                {"metric_key": "demo_mon_teep", "period": "2026-11-30", "factory_code": "F01", "line_code": "L01", "expected_value": 63.0},
            ],
        }
    ]

    r1 = await add_source_document(
        db_session, workspace_id=ws["id"], title="生产部规范", doc_role="business_spec", raw_text=spec_v1, actor="biz_alice"
    )
    assert r1["deduplicated"] is False
    # Repeat upload of exact same doc must deduplicate cleanly!
    r1_dup = await add_source_document(
        db_session, workspace_id=ws["id"], title="生产部规范", doc_role="business_spec", raw_text=spec_v1, actor="biz_alice"
    )
    assert r1_dup["deduplicated"] is True

    await add_source_document(
        db_session, workspace_id=ws["id"], title="财务旧口径说明", doc_role="supplement", raw_text=conflict_doc, actor="biz_alice"
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立人工参考答案",
        doc_role="reference_answer",
        structured_tables=ref_tables,
        raw_text="L01参考值：2026-11-23=72%，2026-11-30=63%",
        actor="biz_alice",
    )

    detail = await run_workspace_analysis(db_session, ws["id"], actor="biz_alice")
    # Re-running analyze must not duplicate docs, candidates, or questions!
    doc_cnt_1 = len(detail["documents"])
    cand_cnt_1 = len(detail["candidates"])
    q_cnt_1 = len(detail["questions"])
    assert doc_cnt_1 == 3
    assert q_cnt_1 >= 2  # At least cross-day + scrap/capacity conflicts detected!

    detail_repeat = await run_workspace_analysis(db_session, ws["id"], actor="biz_alice")
    assert len(detail_repeat["documents"]) == doc_cnt_1
    assert len(detail_repeat["candidates"]) == cand_cnt_1
    assert len(detail_repeat["questions"]) == q_cnt_1

    # Verify verbatim provenance & structured options on conflict questions
    q0 = detail_repeat["questions"][0]
    assert len(q0["provenance"]) >= 1
    assert q0["provenance"][0]["doc_title"]
    assert q0["provenance"][0]["excerpt"]
    assert len(q0["options"]) >= 2

    # Answer question -> updates affected candidate & survives page reload (`get_workspace_detail`)
    ans = await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=q0["id"],
        action="answer",
        expected_revision=q0["revision"],
        actor="biz_alice",
        actor_role="business_user",
        selected_option=q0["recommended_option"],
        reason="生产部确认按开班日归属",
    )
    assert ans["ok"] is True
    assert ans["delegated_to_tech"] is False
    assert ans["question"]["status"] == "answered"

    reloaded = await get_workspace_detail(db_session, ws["id"], include_technical=False)
    assert reloaded is not None
    q0_after = next(q for q in reloaded["questions"] if q["id"] == q0["id"])
    assert q0_after["status"] == "answered"
    assert q0_after["selected_option"] == q0["recommended_option"]
    assert len(q0_after["audit_log"]) >= 1

    # Withdraw (undo) answer cleanly!
    wd = await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=q0["id"],
        action="withdraw",
        expected_revision=q0_after["revision"],
        actor="biz_alice",
        actor_role="business_user",
        reason="发现需要重新核对夜班交接时刻",
    )
    assert wd["question"]["status"] == "open"
    assert wd["question"]["selected_option"] is None

    # Free-text custom answer containing SQL-like string MUST route to tech_builder, NEVER executed as SQL!
    q1 = next(q for q in reloaded["questions"] if q["id"] != q0["id"])
    custom_res = await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=q1["id"],
        action="answer",
        expected_revision=q1["revision"],
        actor="biz_alice",
        actor_role="business_user",
        custom_answer="按特殊排班表折算；DROP TABLE line_shift_prod; --",
        reason="需要财务特批逻辑",
    )
    assert custom_res["delegated_to_tech"] is True
    assert custom_res["question"]["status"] == "delegated"
    assert custom_res["question"]["assigned_role"] == "tech_builder"


# ---------------------------------------------------------------------------
# B02: RBAC & Data-Scope Enforcement (HTTP-Level)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b02_rbac_business_user_isolation_and_unauthorized_source_403(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await init_isolated_demo_env(db_session, actor="admin")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    # Create a private restricted datasource NOT granted to biz_li
    secret_db = _create_reconciliation_sqlite(tmp_path)
    secret_ds = await _register_sqlite_ds(
        db_session,
        name="secret_finance_ds",
        db_path=secret_db,
    )

    biz_principal = Principal(
        mode="local",
        user_id="u_biz_1",
        username="biz_li",
        display_name="业务员小李",
        role="user",
        groups=("ops_team",),
        verified=True,
    )

    async def _override_session():
        yield db_session

    async def _fake_auth_sources(_sess: Any, _actor: Any) -> set[str]:
        # Grant ONLY teep_ds to biz_li; secret_ds is NOT authorized!
        return {teep_ds.id}

    fastapi_app.dependency_overrides[get_session] = _override_session
    monkeypatch.setattr(deps, "current_principal", lambda: biz_principal)
    monkeypatch.setattr("app.modeling.analyzer.authorized_metric_source_ids", _fake_auth_sources)
    monkeypatch.setattr("app.data.semantic_metrics.authorized_metric_source_ids", _fake_auth_sources)
    token = set_principal(biz_principal)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=fastapi_app),
            base_url="http://testserver",
        ) as client:
            # 1. Unauthorized datasource must be rejected with 403!
            r_unauth = await client.post(
                "/api/modeling/workspaces",
                json={"name": "越权探查测试", "source_ids": [secret_ds.id]},
            )
            assert r_unauth.status_code == 403

            # 2. Authorized datasource succeeds for business user!
            r_ws = await client.post(
                "/api/modeling/workspaces",
                json={"name": "业务自助建模测试", "domain_label": "制造", "source_ids": [teep_ds.id]},
            )
            assert r_ws.status_code == 201
            ws_id = r_ws.json()["id"]

            r_doc = await client.post(
                f"/api/modeling/workspaces/{ws_id}/documents",
                json={
                    "title": "业务说明",
                    "doc_role": "business_spec",
                    "raw_text": "夜班跨零点归入开班日，TEEP = 设备计划利用率 × OEE。",
                },
            )
            assert r_doc.status_code == 201

            r_an = await client.post(f"/api/modeling/workspaces/{ws_id}/analyze")
            assert r_an.status_code == 200
            body = r_an.json()
            assert body["caller_role"] == "business_user"
            assert body["can_publish"] is False
            assert body["can_view_technical"] is False
            # ZERO technical SQL/column/table fields leaked to business user!
            assert len(body["candidates"]) >= 1
            for cand in body["candidates"]:
                assert "technical" not in cand["payload"]

            cand0 = body["candidates"][0]
            # 3. Business user gets 403 when trying to edit `technical` mapping
            r_patch_tech = await client.patch(
                f"/api/modeling/workspaces/{ws_id}/candidates/{cand0['id']}",
                json={"expected_revision": cand0["revision"], "technical": {"sql_template": "SELECT 1"}},
            )
            assert r_patch_tech.status_code == 403

            # 4. Business user gets 403 on publish, rollback, and demo seed!
            r_pub = await client.post(
                f"/api/modeling/workspaces/{ws_id}/publish",
                json={
                    "expected_revision": body["revision"],
                    "selected_candidate_keys": [cand0["candidate_key"]],
                    "request_id": "biz_try_pub",
                },
            )
            assert r_pub.status_code == 403

            r_rb = await client.post(
                f"/api/modeling/workspaces/{ws_id}/rollback",
                json={"expected_revision": body["revision"], "target_snapshot_version": 1},
            )
            assert r_rb.status_code == 403

            r_seed = await client.post("/api/modeling/demo/seed")
            assert r_seed.status_code == 403
    finally:
        reset_principal(token)
        fastapi_app.dependency_overrides.pop(get_session, None)


# ---------------------------------------------------------------------------
# B03: Legacy Buggy TEEP vs Candidate v2 Trial Verification & Failed Metric Blocking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b03_teep_reconciliation_legacy_bug_vs_candidate_and_failed_metric_blocks(
    db_session: AsyncSession, tmp_path: Path
):
    db_path = _create_reconciliation_sqlite(tmp_path)
    ds = await _register_sqlite_ds(db_session, name="teep_reconcile_ds", db_path=db_path)

    # Register LEGACY BUGGY live metric: sums full_day_theory_racks across 2 shifts AND subtracts unscoped scrap_log!
    buggy_sql = (
        "SELECT stat_date AS period, "
        "ROUND((SUM(good_racks) - (SELECT COALESCE(SUM(scrap_racks), 0) FROM scrap_log)) * 100.0 "
        "/ NULLIF(SUM(full_day_theory_racks), 0), 2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    await create_metric(
        db_session,
        {
            "key": "reconcile_teep_legacy",
            "name": "旧口径 TEEP（含双倍产能与跨期报废缺陷）",
            "source_id": ds.id,
            "calc_mode": "sql_template",
            "sql_template": buggy_sql,
            "date_column": "stat_date",
            "unit": "%",
            "status": "enabled",
            "dimensions": [
                {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                {"key": "object_id", "label": "产线", "column": "object_id"},
                {"key": "shift_code", "label": "班次", "column": "shift_code"},
            ],
        },
    )

    ws = await create_workspace(
        db_session,
        name="B03 独立对账与阻断验证",
        domain_label="制造业",
        source_ids=[ds.id],
        owner="builder_chen",
    )
    # Independent reference answer: 2026-11-23 F01/L01 = 72.22%
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="独立人工核算参考值",
        doc_role="reference_answer",
        structured_tables=[
            {
                "sheet": "TEEP核对",
                "headers": ["metric_key", "period", "factory_code", "object_id", "expected_value"],
                "rows": [
                    {
                        "metric_key": "reconcile_teep_legacy",
                        "period": "2026-11-23",
                        "factory_code": "F01",
                        "object_id": "L01",
                        "expected_value": 72.22,
                    }
                ],
            }
        ],
        actor="builder_chen",
    )

    # Candidate A: CORRECTED TEEP v2 SQL (uses theory_racks_shift & date-scoped scrap -> exact 72.22%!)
    correct_sql = (
        "SELECT stat_date AS period, "
        "ROUND((SUM(good_racks) - COALESCE((SELECT SUM(s.scrap_racks) FROM scrap_log s "
        "WHERE s.prod_date = line_shift_prod.stat_date AND s.object_id = line_shift_prod.object_id), 0)) * 100.0 "
        "/ NULLIF(SUM(theory_racks_shift), 0), 2) AS value "
        "FROM line_shift_prod WHERE {{where}} GROUP BY stat_date"
    )
    cand_good = ModelingCandidate(
        id=new_id(),
        workspace_id=ws["id"],
        kind="metric",
        candidate_key="metric:reconcile_teep_good",
        label="修正后 TEEP v2",
        status="confirmed",
        verification_status="unverified",
        epistemic_type="business_rule",
        target_ref="reconcile_teep_legacy",
        payload={
            "business_summary": "按班次预聚合且限定发生日报废的 TEEP v2 口径",
            "unit": "%",
            "technical": {
                "key": "reconcile_teep_legacy",
                "source_id": ds.id,
                "calc_mode": "sql_template",
                "sql_template": correct_sql,
                "date_column": "stat_date",
                "unit": "%",
                "dimensions": [
                    {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                    {"key": "object_id", "label": "产线", "column": "object_id"},
                    {"key": "shift_code", "label": "班次", "column": "shift_code"},
                ],
            },
        },
        provenance=[],
        revision=1,
    )
    # Candidate B: DELIBERATELY BROKEN metric (keeps buggy SQL -> 29.17% vs 72.22% reference!)
    cand_bad = ModelingCandidate(
        id=new_id(),
        workspace_id=ws["id"],
        kind="metric",
        candidate_key="metric:reconcile_teep_bad",
        label="未修复错误口径 TEEP",
        status="confirmed",
        verification_status="unverified",
        epistemic_type="business_rule",
        target_ref="reconcile_teep_legacy",
        payload={
            "business_summary": "未修复的旧口径",
            "unit": "%",
            "technical": {
                "key": "reconcile_teep_legacy",
                "source_id": ds.id,
                "calc_mode": "sql_template",
                "sql_template": buggy_sql,
                "date_column": "stat_date",
                "unit": "%",
                "dimensions": [
                    {"key": "factory_code", "label": "工厂", "column": "factory_code"},
                    {"key": "object_id", "label": "产线", "column": "object_id"},
                ],
            },
        },
        provenance=[],
        revision=1,
    )
    db_session.add_all([cand_good, cand_bad])
    await db_session.commit()

    v_res = await verify_workspace_candidates(
        db_session,
        ws["id"],
        sample_periods=["2026-11-23"],
        scope={"factory_code": "F01", "object_id": "L01"},
        tolerance_pp=0.1,
    )
    assert v_res["ok"] is True

    await db_session.refresh(cand_good)
    await db_session.refresh(cand_bad)

    # Good candidate matches exact 72.22% while side-by-side live_value exposes the legacy 29.17% bug!
    assert cand_good.verification_status == "verified"
    assert cand_good.blocks_formal_alert is False
    good_comp = cand_good.verification_report["comparisons"][0]
    assert good_comp["candidate_value"] == pytest.approx(72.22, abs=0.02)
    assert good_comp["reference_value"] == pytest.approx(72.22, abs=0.02)
    assert good_comp["live_value"] == pytest.approx(29.17, abs=0.05)

    # Bad candidate fails reconciliation -> blocks formal alerts, publish, and watch creation!
    assert cand_bad.verification_status == "failed"
    assert cand_bad.blocks_formal_alert is True
    impact_bad = await preview_publish_impact(
        db_session, workspace_id=ws["id"], selected_candidate_keys=[cand_bad.candidate_key]
    )
    assert impact_bad["can_publish"] is False
    assert any(b["code"] == "verification_failed" for b in impact_bad["blockers"])

    with pytest.raises(MonitoringValidationError):
        await create_watch_draft_from_modeling(
            db_session,
            workspace_id=ws["id"],
            candidate_key=cand_bad.candidate_key,
            name="错误指标试图建监控",
            scope={"factory_code": "F01", "object_id": "L01"},
            explicit_all_scope=False,
            monitoring_target={"mode": "overall", "split_by": []},
            actor="builder_chen",
        )


# ---------------------------------------------------------------------------
# B04 & B05: Multi-Object Per-Line Monitoring, CJK NL Scope, Invalid 422, Zero Fake 100x Lift
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b04_b05_per_object_disambiguation_cjk_nl_422_and_no_fake_100x(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await init_isolated_demo_env(db_session, actor="tester")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    # Add same-name line `L01` in ANOTHER factory `F02` + missing day for L03 + new line `L05`!
    conn = sqlite3.connect(str(teep_ds.database))
    conn.executemany(
        "INSERT OR IGNORE INTO synth_line_master VALUES (?, ?, ?, 'molding', 1.0, 'active')",
        [
            ("F02", "L01", "二厂发泡线 L01"),
            ("F01", "L05", "新投产发泡线 L05"),
        ],
    )
    start_d = date(2026, 10, 6)
    for offset in range(75):
        d = start_d + timedelta(days=offset)
        d_str = d.isoformat()
        nxt = (d + timedelta(days=1)).isoformat()
        for shift, st_ts, en_ts in (("day", f"{d_str} 08:00:00", f"{d_str} 20:00:00"), ("night", f"{d_str} 20:00:00", f"{nxt} 08:00:00")):
            conn.execute(
                "INSERT INTO synth_line_production "
                "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                "VALUES ('F02', 'L01', ?, ?, ?, ?, 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 538.4, 100.0, 1)",
                (d_str, shift, st_ts, en_ts),
            )
            conn.execute(
                "INSERT INTO synth_scrap_events (factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                "VALUES ('F02', 'L01', ?, ?, 'P01', 20.0)",
                (d_str, shift),
            )
    # Delete 2026-12-01 for F01/L03 so missing_data is tested
    conn.execute("DELETE FROM synth_line_production WHERE stat_date='2026-12-01' AND factory_code='F01' AND line_code='L03'")
    # Add brand new line F01/L05 with only 2 days of history!
    for d_str in ("2026-12-18", "2026-12-19"):
        nxt = (date.fromisoformat(d_str) + timedelta(days=1)).isoformat()
        for shift, st_ts, en_ts in (("day", f"{d_str} 08:00:00", f"{d_str} 20:00:00"), ("night", f"{d_str} 20:00:00", f"{nxt} 08:00:00")):
            conn.execute(
                "INSERT INTO synth_line_production "
                "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                "VALUES ('F01', 'L05', ?, ?, ?, ?, 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 538.4, 100.0, 1)",
                (d_str, shift, st_ts, en_ts),
            )
    conn.commit()
    conn.close()

    # B05-a: CJK-adjacent NL parsing (zero spaces!)
    nl_cjk = await parse_nl_watch_draft(
        db_session,
        prompt="每天检查F01工厂L01产线的TEEP，连续两天低于上周同日3个点自动分析",
        preferred_metric_key="demo_mon_teep",
    )
    assert nl_cjk["draft_config"]["scope"] == {"factory_code": "F01", "object_id": "L01"}
    assert nl_cjk["scope_valid"] is True

    # B05-b: Nonexistent object code flagged invalid, and direct watch creation rejects with 422!
    nl_bad = await parse_nl_watch_draft(
        db_session,
        prompt="每天检查F01工厂L99产线的TEEP",
        preferred_metric_key="demo_mon_teep",
    )
    assert nl_bad["scope_valid"] is False
    with pytest.raises(MonitoringValidationError):
        await create_watch(
            db_session,
            name="非法对象测试",
            metric_key="demo_mon_teep",
            draft_config={"scope": {"factory_code": "F01", "object_id": "L99"}},
            owner="tester",
        )
    with pytest.raises(MonitoringValidationError):
        await create_watch(
            db_session,
            name="非法键测试",
            metric_key="demo_mon_teep",
            draft_config={"scope": {"unknown_col": "X"}},
            owner="tester",
        )

    # B04-a: Per-object watch with same-name `L01` in F01 & F02 -> parent factory disambiguates cleanly!
    w_per = await create_watch(
        db_session,
        name="全厂逐线监控（防汇总掩盖）",
        metric_key="demo_mon_teep",
        draft_config={
            "scope": {},
            "explicit_all_scope": True,
            "monitoring_target": {
                "mode": "both",
                "split_by": ["object_id"],
                "include_parent_dims": True,
                "new_object_policy": "auto_include_authorized",
            },
            "rule": {"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 2},
            "baseline": {"kind": "same_weekday_median", "lookback_weeks": 8, "min_points": 3},
        },
        owner="tester",
    )
    await create_watch_version(
        db_session,
        watch_id=w_per["id"],
        expected_revision=int(w_per["revision"]),
        actor="tester",
        config=None,
    )
    replay = await run_watch_replay(
        db_session,
        watch_id=w_per["id"],
        start_period="2026-11-25",
        end_period="2026-12-03",
        run_reconciliation=False,
    )
    subj_map = {s["scope_label"]: s for s in replay["by_subject"]}
    # Verify F01/L01 triggered while F02/L01 (same object_id, different factory!) stayed healthy!
    f01_l01 = next(s for s in replay["by_subject"] if s["scope"] == {"factory_code": "F01", "object_id": "L01"})
    f02_l01 = next(s for s in replay["by_subject"] if s["scope"] == {"factory_code": "F02", "object_id": "L01"})
    f01_l03 = next(s for s in replay["by_subject"] if s["scope"] == {"factory_code": "F01", "object_id": "L03"})
    assert len(f01_l01["triggered_dates"]) >= 1
    assert len(f02_l01["triggered_dates"]) == 0
    # Missing data on 2026-12-01 for F01/L03 must NOT be treated as normal!
    day_1201 = next(d for d in f01_l03["daily_details"] if d["period"] == "2026-12-01")
    assert day_1201["gate_status"] in ("missing_data", "insufficient_history")
    # Overall masked F01/L01 anomaly must be explicitly surfaced!
    assert len(replay["masked_by_overall_anomalies"]) >= 1
    assert len(subj_map) >= 5

    # B04-b: Immediate permission revocation blocks check!
    async def _revoked_sources(_sess: Any, _actor: Any) -> set[str]:
        return set()

    monkeypatch.setattr("app.api.deps.auth_mode", lambda: "local")
    monkeypatch.setattr("app.data.semantic_metrics.authorized_metric_source_ids", _revoked_sources)
    monkeypatch.setattr("app.monitoring.diagnose.authorized_metric_source_ids", _revoked_sources)
    revoked_principal = Principal(
        mode="local", user_id="u_rev", username="revoked_u", display_name="已撤权用户", role="user", groups=("normal",), verified=True
    )
    revoked_res = await execute_watch_check(
        db_session,
        watch_id=w_per["id"],
        target_period="2026-11-30",
        principal=revoked_principal,
    )
    assert revoked_res["ok"] is False
    assert revoked_res.get("status") == "permission_revoked"
    assert revoked_res.get("notifications_sent", 0) == 0
    monkeypatch.undo()

    # B05-c: Single-line diagnosis (control cohort = 0/0) MUST NEVER produce fake `100x` lift!
    diag = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="demo_mon_teep",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "object_id": "L01"},
            investigation_config={"enabled": True, "mode": "deterministic"},
        ),
    )
    assert "100x" not in diag["summary_markdown"]
    assert "100倍" not in diag["summary_markdown"]
    assert "100.0x" not in diag["summary_markdown"]
    tree = diag.get("attribution_tree") or {}
    l3 = (tree.get("stages") or {}).get("l3_topology_events") or {}
    for ev in l3.get("enriched_events") or []:
        if int(ev.get("ctrl_cohort_size") or 0) == 0 or int(ev.get("ctrl_hit_entities") or 0) == 0:
            assert ev.get("lift") is None


# ---------------------------------------------------------------------------
# B06: v2 Spec 3-Way Diff, Local Override Protection, CAS 409, Mid-Publish Rollback, Idempotency & Watch Coexistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b06_v2_three_way_diff_cas_atomic_rollback_idempotency_and_watch_coexistence(
    db_session: AsyncSession, tmp_path: Path
):
    await init_isolated_demo_env(db_session, actor="builder_a")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    ws = await create_workspace(
        db_session,
        name="B06 升级回退与并发测试",
        domain_label="制造业",
        source_ids=[teep_ds.id],
        owner="builder_a",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="TEEP 规范 v1",
        doc_role="business_spec",
        version_label="v1",
        raw_text="夜班跨零点归入开班日。报废按生产发生日归属。TEEP = 设备计划利用率 × OEE。",
        actor="builder_a",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="L01参考答案",
        doc_role="reference_answer",
        structured_tables=[
            {
                "sheet": "核对",
                "headers": ["metric_key", "period", "factory_code", "line_code", "expected_value"],
                "rows": [
                    {"metric_key": "demo_mon_teep", "period": "2026-11-23", "factory_code": "F01", "line_code": "L01", "expected_value": 72.0},
                ],
            }
        ],
        actor="builder_a",
    )
    detail = await run_workspace_analysis(db_session, ws["id"], actor="builder_a")
    # Answer all open questions so publish is unblocked
    for q in detail["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session,
                workspace_id=ws["id"],
                question_id=q["id"],
                action="answer",
                expected_revision=q["revision"],
                actor="builder_a",
                selected_option=q["recommended_option"],
                reason="v1确认",
            )
    await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.5)

    # Create TWO watches on `demo_mon_teep`: W_keep (pinned to old) and W_migrate (will selectively migrate)
    w_keep = await create_watch(
        db_session,
        name="旧监控-保留不动",
        metric_key="demo_mon_teep",
        draft_config={"scope": {"factory_code": "F01", "object_id": "L01"}},
        owner="builder_a",
    )
    await create_watch_version(db_session, watch_id=w_keep["id"], expected_revision=int(w_keep["revision"]), actor="builder_a", config=None)
    await transition_watch_state(db_session, watch_id=w_keep["id"], target_state="shadow", expected_revision=2)

    w_migrate = await create_watch(
        db_session,
        name="旧监控-勾选迁移",
        metric_key="demo_mon_teep",
        draft_config={"scope": {"factory_code": "F01", "object_id": "L02"}},
        owner="builder_a",
    )
    await create_watch_version(db_session, watch_id=w_migrate["id"], expected_revision=int(w_migrate["revision"]), actor="builder_a", config=None)
    await transition_watch_state(db_session, watch_id=w_migrate["id"], target_state="shadow", expected_revision=2)

    detail = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    assert detail is not None
    teep_cand = next(c for c in detail["candidates"] if c["kind"] == "metric" and c["target_ref"] == "demo_mon_teep")

    # 1. CAS conflict check: stale expected_revision -> MonitoringConflictError (409)
    with pytest.raises(MonitoringConflictError):
        await publish_workspace_candidates(
            db_session,
            workspace_id=ws["id"],
            selected_candidate_keys=[teep_cand["candidate_key"]],
            expected_revision=detail["revision"] + 99,
            request_id="req_stale_cas",
            actor="builder_a",
        )

    # 2. Simulated failure mid-publish MUST roll back atomically with ZERO partial writes or snapshots!
    live_before = await get_metric(db_session, "demo_mon_teep")
    ver_before = live_before.version
    with pytest.raises(MonitoringValidationError, match="simulated_mid_publish_failure"):
        await publish_workspace_candidates(
            db_session,
            workspace_id=ws["id"],
            selected_candidate_keys=[teep_cand["candidate_key"]],
            expected_revision=detail["revision"],
            request_id="req_sim_fail",
            actor="builder_a",
            _simulate_failure_after_step=1,
        )
    live_after_fail = await get_metric(db_session, "demo_mon_teep")
    assert live_after_fail.version == ver_before
    snaps_after_fail = (
        await db_session.execute(
            select(ModelingPublishSnapshot).where(ModelingPublishSnapshot.workspace_id == ws["id"])
        )
    ).scalars().all()
    assert len(snaps_after_fail) == 0

    # 3. Real atomic publish with selective watch migration (only `w_migrate` switches; `w_keep` stays untouched!)
    pub1 = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[teep_cand["candidate_key"]],
        expected_revision=detail["revision"],
        request_id="req_pub_v1",
        actor="builder_a",
        watch_migration_mode="migrate_selected",
        selected_watch_ids=[w_migrate["id"]],
        reason="首次原子发布 v1",
    )
    assert pub1["ok"] is True
    assert pub1["idempotent_replay"] is False
    assert pub1["snapshot_version"] == 1

    # Repeat exact same `request_id` -> idempotent replay, ZERO duplicate snapshots or watch versions!
    pub1_dup = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[teep_cand["candidate_key"]],
        expected_revision=detail["revision"],  # even with original revision!
        request_id="req_pub_v1",
        actor="builder_a",
        watch_migration_mode="migrate_selected",
        selected_watch_ids=[w_migrate["id"]],
    )
    assert pub1_dup["idempotent_replay"] is True
    assert pub1_dup["snapshot_version"] == 1

    # Verify old watch protection: w_keep stayed at v1 while w_migrate got new version v2!
    wk_row = await db_session.get(MetricWatch, w_keep["id"])
    wm_row = await db_session.get(MetricWatch, w_migrate["id"])
    assert wk_row is not None and wk_row.active_version == 1
    assert wm_row is not None and wm_row.active_version == 2

    # 4. Record a customer local override on `cross_day_attribution`, then import v2 spec!
    cand_row = (
        await db_session.execute(
            select(ModelingCandidate).where(
                ModelingCandidate.workspace_id == ws["id"],
                ModelingCandidate.candidate_key == teep_cand["candidate_key"],
            )
        )
    ).scalar_one()
    cand_row.payload = {**(cand_row.payload or {}), "cross_day_attribution": "factory_calendar"}
    cand_row.local_override_fields = list(set(cand_row.local_override_fields or []) | {"cross_day_attribution"})
    await db_session.commit()

    live_desc_before_v2 = (await get_metric(db_session, "demo_mon_teep")).description
    v2_res = await import_revised_spec_and_diff(
        db_session,
        workspace_id=ws["id"],
        title="TEEP 规范 v2（修订版）",
        version_label="v2",
        raw_text="1. 夜班跨零点归入结束日。\n2. 建议异常阈值调整为 4.5 个百分点。",
        candidate_key=teep_cand["candidate_key"],
        actor="builder_a",
    )
    assert v2_res["ok"] is True
    # Live metric & old watch MUST remain completely unchanged while reviewing v2 diff!
    assert (await get_metric(db_session, "demo_mon_teep")).description == live_desc_before_v2
    item0 = v2_res["diff_items"][0]
    by_field = {f["field"]: f for f in item0["fields"]}
    assert by_field["cross_day_attribution"]["state"] == "conflict"
    assert by_field["cross_day_attribution"]["is_local_override_protected"] is True
    assert by_field["cross_day_attribution"]["auto_acceptable"] is False
    assert by_field["threshold_hint"]["state"] in ("new", "update")
    assert by_field["threshold_hint"]["auto_acceptable"] is True

    # Accept ONLY `threshold_hint`, reject `cross_day_attribution` -> local override preserved!
    app_v2 = await apply_v2_diff_decisions(
        db_session,
        workspace_id=ws["id"],
        candidate_key=teep_cand["candidate_key"],
        accept_fields=["threshold_hint"],
        reject_fields=["cross_day_attribution"],
        actor="builder_a",
    )
    assert app_v2["accepted_fields"] == ["threshold_hint"]
    assert app_v2["rejected_fields"] == ["cross_day_attribution"]
    await db_session.refresh(cand_row)
    assert cand_row.payload["cross_day_attribution"] == "factory_calendar"
    assert cand_row.payload["threshold_hint"] == "4.5 pp"

    # 5. Safe rollback to pre-snapshot-v1 state!
    ws_now = await db_session.get(ModelingWorkspace, ws["id"])
    assert ws_now is not None
    from sqlalchemy import event
    commits = []
    event.listen(db_session.sync_session, "after_commit", commits.append)
    rb = await rollback_publish_snapshot(
        db_session,
        workspace_id=ws["id"],
        target_snapshot_version=1,
        expected_revision=ws_now.revision,
        request_id="req_rb_b06_1",
        actor="builder_a",
        reason="回归验证安全回退",
    )
    assert rb["ok"] is True
    assert rb["action"] == "rollback"
    assert len(commits) == 1  # model, watch version and activation in a single transaction
    await db_session.refresh(wm_row)
    assert wm_row.active_version == 3
    from app.monitoring.quality import snapshot_metric_definition
    restored = await get_metric(db_session, "demo_mon_teep")
    versions = list(await db_session.scalars(select(MetricWatchVersion).where(
        MetricWatchVersion.watch_id == wm_row.id).order_by(MetricWatchVersion.version)))
    assert len(versions) == 3 and versions[2].rolled_back_from_version == 1
    assert versions[2].rule_config == versions[0].rule_config
    assert versions[2].metric_version == restored.version > versions[0].metric_version
    assert versions[2].definition_hash == snapshot_metric_definition(
        restored, timezone_name=versions[2].timezone).definition_hash


# ---------------------------------------------------------------------------
# B07: New Objects & Unknown Event Codes Discovery, Reject Memory & Human Review Case Memory
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b07_new_object_unknown_code_reject_memory_and_review_case_memory(
    db_session: AsyncSession, tmp_path: Path
):
    await init_isolated_demo_env(db_session, actor="tester")
    teep_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_TEEP_SOURCE_NAME))
    ).scalar_one()

    # Inject a brand-new production line `L09` and a brand-new unknown event code `NEW_SENSOR_DRIFT`!
    conn = sqlite3.connect(str(teep_ds.database))
    conn.execute(
        "INSERT OR IGNORE INTO synth_line_master VALUES ('F01', 'L09', '新产线 L09', 'molding', 1.0, 'active')"
    )
    conn.execute(
        "INSERT INTO synth_line_production "
        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
        "VALUES ('F01', 'L09', '2026-12-19', 'day', '2026-12-19 08:00:00', '2026-12-19 20:00:00', "
        " 34560.0, 0.0, 34560.0, 31104.0, 60.0, 1.0, 0.0, 538.4, 100.0, 1)"
    )
    conn.execute(
        "INSERT INTO synth_line_events "
        "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary) "
        "VALUES ('F01', 'L01', 'day', '2026-12-19 10:00:00', '2026-12-19 10:15:00', 'NEW_SENSOR_DRIFT', 'WARN', 'WO-NEW-1', 1, '新传感器调试抖动')"
    )
    conn.commit()
    conn.close()

    ws = await create_workspace(
        db_session, name="B07 日常漂移发现测试", domain_label="制造业", source_ids=[teep_ds.id], owner="tester"
    )
    scan1 = await scan_maintenance_drift(
        db_session,
        workspace_id=ws["id"],
        known_event_codes=["SCHEDULE_REDUCTION", "EQUIPMENT_STOP", "ROUTINE_CALIBRATION"],
    )
    assert any(o["code"] == "L09" for o in scan1["new_objects"])
    assert any(c["code"] == "NEW_SENSOR_DRIFT" for c in scan1["unknown_codes"])

    # Reject `NEW_SENSOR_DRIFT` question with reason -> repeat scan MUST suppress it!
    detail = await get_workspace_detail(db_session, ws["id"])
    assert detail is not None
    q_code = next(q for q in detail["questions"] if "NEW_SENSOR_DRIFT" in q["title"] or "NEW_SENSOR_DRIFT" in q["question_key"])
    await resolve_modeling_question(
        db_session,
        workspace_id=ws["id"],
        question_id=q_code["id"],
        action="reject",
        expected_revision=q_code["revision"],
        actor="biz_wang",
        reason="传感器调试噪音，忽略不纳入归因事件",
    )

    scan2 = await scan_maintenance_drift(
        db_session,
        workspace_id=ws["id"],
        known_event_codes=["SCHEDULE_REDUCTION", "EQUIPMENT_STOP", "ROUTINE_CALIBRATION"],
    )
    assert not any(c["code"] == "NEW_SENSOR_DRIFT" for c in scan2["unknown_codes"])
    assert any("NEW_SENSOR_DRIFT" in k for k in scan2["suppressed_rejected_keys"])

    # Human review case memory: persist a confirmed review on a demo_mon_teep incident,
    # then verify subsequent `execute_metric_diagnosis` surfaces it as read-only reference without altering verdict!
    inc = (
        await db_session.execute(
            select(MetricIncident).where(MetricIncident.metric_key == "demo_mon_teep")
        )
    ).scalars().first()
    if inc is None:
        w = (
            await db_session.execute(select(MetricWatch).where(MetricWatch.metric_key == "demo_mon_teep"))
        ).scalars().first()
        inc = MetricIncident(
            id=new_id(),
            episode_key="ep_b07_mem",
            watch_id=w.id if w else "w_b07",
            watch_version=1,
            metric_key="demo_mon_teep",
            scope_hash="sh_b07",
            scope_label="工厂=F01 · 产线=L01",
            direction="drop",
            state="confirmed",
            resolution_state="confirmed",
            first_period="2026-11-30",
            latest_period="2026-12-01",
            summary_title="L01 TEEP 下滑历史确认案例",
            revision=1,
        )
        db_session.add(inc)
        await db_session.flush()

    ev = MetricIncidentEvent(
        id=new_id(),
        incident_id=inc.id,
        request_id="req_b07_confirm",
        action="confirm",
        from_state="open",
        to_state="confirmed",
        actor="plant_mgr",
        reason="现场确认夜班排产调减 96 分钟",
        evidence_refs=["wo:SHIFT-20261130"],
        meta={
            "root_cause_note": "客户临时调整发泡件夜班交付节拍导致排产缩短",
            "improvement_action": "提前 24 小时同步客户排产变更单",
        },
        created_at=utcnow(),
    )
    db_session.add(ev)
    await db_session.commit()

    mem_items = await retrieve_review_case_memory(
        db_session,
        metric_key="demo_mon_teep",
        scope={"factory_code": "F01", "line_code": "L01"},
    )
    assert len(mem_items) >= 1
    assert mem_items[0]["advisory_only"] is True
    assert "排产" in mem_items[0]["root_cause_note"]

    diag = await execute_metric_diagnosis(
        db_session,
        DiagnosisRequest(
            metric_key="demo_mon_teep",
            base_period="2026-11-23",
            target_period="2026-11-30",
            scope={"factory_code": "F01", "line_code": "L01"},
            investigation_config={"enabled": True, "mode": "deterministic"},
        ),
    )
    refs = diag.get("historical_review_references") or []
    assert len(refs) >= 1
    assert all(r["advisory_only"] is True for r in refs)
    # Diagnosis numeric facts remain strictly deterministic (72.0 -> 63.0)!
    assert diag["base_value"] == pytest.approx(72.0, abs=0.2)
    assert diag["target_value"] == pytest.approx(63.0, abs=0.2)


# ---------------------------------------------------------------------------
# B08: Cross-Industry Order Fulfillment SLA Reuse & SQLite/PostgreSQL DDL Check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b08_cross_industry_order_fulfillment_sla_reuse_and_pg_ddl(
    db_session: AsyncSession, tmp_path: Path
):
    await init_isolated_demo_env(db_session, actor="ops_builder")
    sla_ds = (
        await db_session.execute(select(DataSource).where(DataSource.name == DEMO_SLA_SOURCE_NAME))
    ).scalar_one()

    # Run EXACT SAME modeling engine on Logistics Order Fulfillment SLA (zero manufacturing code!)
    ws = await create_workspace(
        db_session,
        name="B08 物流订单履约率跨行业建模",
        domain_label="供应链物流",
        source_ids=[sla_ds.id],
        owner="ops_builder",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="物流履约率口径规范 v1",
        doc_role="business_spec",
        raw_text="1. 跨零点截单按发货日归属。\n2. 订单准时履约率 = 准时出库率 × 干线准时送达率。\n3. 承运商异常事件关联至仓库编码与日期。",
        actor="ops_builder",
    )
    await add_source_document(
        db_session,
        workspace_id=ws["id"],
        title="WH01 独立参考核对表",
        doc_role="reference_answer",
        structured_tables=[
            {
                "sheet": "WH01_SLA",
                "headers": ["metric_key", "period", "region_code", "warehouse_code", "expected_value"],
                "rows": [
                    {"metric_key": "demo_mon_order_sla", "period": "2026-12-04", "region_code": "EAST", "warehouse_code": "WH01", "expected_value": 89.78},
                    {"metric_key": "demo_mon_order_sla", "period": "2026-12-11", "region_code": "EAST", "warehouse_code": "WH01", "expected_value": 76.24},
                ],
            }
        ],
        actor="ops_builder",
    )
    detail = await run_workspace_analysis(db_session, ws["id"], actor="ops_builder")
    sla_cand = next(c for c in detail["candidates"] if c["kind"] == "metric" and c["target_ref"] == "demo_mon_order_sla")

    # Resolve any open questions, verify side-by-side against WH01 reference answers, publish & draft per-warehouse watch!
    for q in detail["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session,
                workspace_id=ws["id"],
                question_id=q["id"],
                action="answer",
                expected_revision=q["revision"],
                actor="ops_builder",
                selected_option=q["recommended_option"],
            )
    v_sla = await verify_workspace_candidates(
        db_session, ws["id"], candidate_keys=[sla_cand["candidate_key"]], tolerance_pp=0.5
    )
    assert v_sla["verified_count"] >= 1

    ws_now = await db_session.get(ModelingWorkspace, ws["id"])
    assert ws_now is not None
    pub = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=[sla_cand["candidate_key"]],
        expected_revision=ws_now.revision,
        request_id="req_sla_pub_v1",
        actor="ops_builder",
    )
    assert pub["ok"] is True

    draft_w = await create_watch_draft_from_modeling(
        db_session,
        workspace_id=ws["id"],
        candidate_key=sla_cand["candidate_key"],
        name="华东多仓逐仓履约监控",
        scope={},
        explicit_all_scope=True,
        monitoring_target={"mode": "per_object", "split_by": ["warehouse_code"], "include_parent_dims": True},
        rule={"direction": "down", "drop_pp": 5.0, "change_unit": "pp", "consecutive": 2},
        actor="ops_builder",
    )
    assert draft_w["auto_activated"] is False
    assert draft_w["notifications_enabled"] is False

    replay = await run_watch_replay(
        db_session,
        watch_id=draft_w["watch"]["id"],
        start_period="2026-12-06",
        end_period="2026-12-15",
        run_reconciliation=False,
    )
    wh01 = next(s for s in replay["by_subject"] if s["scope"].get("warehouse_code") == "WH01")
    wh02 = next(s for s in replay["by_subject"] if s["scope"].get("warehouse_code") == "WH02")
    assert len(wh01["triggered_dates"]) >= 1
    assert len(wh02["triggered_dates"]) == 0

    # Verify SQLite & PostgreSQL DDL compilation for ALL 5 new `models_modeling.py` tables!
    modeling_tables = [
        ModelingWorkspace.__table__,
        ModelingSourceDoc.__table__,
        ModelingCandidate.__table__,
        ModelingQuestion.__table__,
        ModelingPublishSnapshot.__table__,
    ]
    for tbl in modeling_tables:
        ddl_sqlite = str(CreateTable(tbl).compile(dialect=sqlite_dialect.dialect()))
        ddl_pg = str(CreateTable(tbl).compile(dialect=postgresql.dialect()))
        assert tbl.name in ddl_sqlite
        assert tbl.name in ddl_pg
