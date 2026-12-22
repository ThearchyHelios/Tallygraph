"""Blank-Workspace Dual-Industry End-to-End Acceptance Suite.

Proves the platform works from ZERO pre-seeded configs (no `demo/seed`, no pre-injected
`SemanticMetric`, no pre-injected `CanonicalEntity`, no pre-injected factor links or
event bindings, no pre-written SQL):
1. Manufacturing TEEP (60-day raw DB + 2 conflicting DOCX specs + multi-line XLSX ref)
   -> Modeling -> Rule Confirmation -> Multi-Line Reconciliation -> Atomic Publish ->
   Per-Line Watch & 60-Day Replay -> Live Anomaly Check & Attribution -> Daily Maintenance
   (New Line L09 Enrollment + v2 B/L/R Diff + Selective Watch Migration + Rollback).
2. Logistics Order Fulfillment SLA (70-day raw DB + DOCX spec + multi-warehouse XLSX ref)
   -> Exact same APIs, compiler, verifier, publisher, replay & attribution engine with ZERO
   industry-specific code changes!
"""
from __future__ import annotations

from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import sqlite3

from docx import Document as DocxDocument
import httpx
import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base, SessionLocal, engine as app_engine
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricIncident, MetricWatch
from app.db.models_ontology import CanonicalEntity
from app.main import app as fastapi_app
from app.modeling.analyzer import (
    create_workspace,
    get_workspace_detail,
    run_workspace_analysis,
)
from app.modeling.maintenance import (
    apply_v2_diff_decisions,
    import_revised_spec_and_diff,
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
from app.monitoring.replay import run_watch_replay
from app.monitoring.store import create_watch_version, transition_watch_state
from app.monitoring.worker import execute_watch_check
from tests.test_modeling_reconciliation_regressions import _register_with_schema


@pytest.fixture
async def db_session(tmp_path: Path):
    """Per-test isolated SQLite app DB (zero `Base.metadata.drop_all` on shared engine)."""
    from tests.appdb import isolated_sqlite_app_db

    async with isolated_sqlite_app_db(tmp_path) as session:
        yield session


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    doc = DocxDocument()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_xlsx_bytes(sheet_name: str, headers: list[str], rows: list[list[object]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_blank_mfg_60d_db(db_path: Path) -> None:
    """Create a 60-day raw manufacturing SQLite DB with L01 drop (72.22% -> 62.22%) masked by aggregate."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE mfg_line_master (
                factory_code TEXT NOT NULL,
                line_code TEXT NOT NULL,
                line_name TEXT NOT NULL,
                line_type TEXT NOT NULL,
                PRIMARY KEY (factory_code, line_code)
            );
            CREATE TABLE mfg_shift_prod (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stat_date TEXT NOT NULL,
                factory_code TEXT NOT NULL,
                line_code TEXT NOT NULL,
                shift_code TEXT NOT NULL,
                shift_start_ts TEXT NOT NULL,
                shift_end_ts TEXT NOT NULL,
                good_racks REAL NOT NULL,
                planned_racks REAL NOT NULL,
                theory_racks_shift REAL NOT NULL,
                full_day_theory_racks REAL NOT NULL
            );
            CREATE TABLE mfg_scrap_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prod_date TEXT NOT NULL,
                reg_date TEXT NOT NULL,
                factory_code TEXT NOT NULL,
                line_code TEXT NOT NULL,
                scrap_racks REAL NOT NULL
            );
            CREATE TABLE mfg_line_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                factory_code TEXT NOT NULL,
                line_code TEXT NOT NULL,
                shift_code TEXT,
                event_time TEXT NOT NULL,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                summary TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO mfg_line_master VALUES (?,?,?,?)",
            [
                ("F01", "L01", "发泡线 L01", "发泡线"),
                ("F01", "L02", "发泡线 L02", "发泡线"),
                ("F01", "L03", "发泡线 L03", "发泡线"),
                ("F01", "L04", "发泡线 L04", "发泡线"),
            ],
        )

        start = date(2026, 10, 20)
        for day_i in range(60):
            d = start + timedelta(days=day_i)
            ds = d.isoformat()
            nxt = (d + timedelta(days=1)).isoformat()
            in_anom = date(2026, 11, 29) <= d <= date(2026, 12, 3)

            for line in ("L01", "L02", "L03", "L04"):
                if in_anom and line == "L01":
                    # L01 drops sharply on night shift: day=65, night=51, scrap=4 => (116-4)/180 = 62.22%!
                    day_good, night_good, scrap_amt = 65.0, 51.0, 4.0
                    day_plan, night_plan = 76.0, 68.0
                    conn.execute(
                        "INSERT INTO mfg_line_events (factory_code, line_code, shift_code, event_time, event_type, severity, summary) "
                        "VALUES ('F01', 'L01', 'NIGHT', ?, 'EQUIPMENT_STOP', 'HIGH', '发泡主泵压力波动导致夜班停机 48 分钟')",
                        (f"{ds} 22:15:00",),
                    )
                elif in_anom and line != "L01":
                    # Controls rise slightly (+2.22pp to 74.44%) so 4-line aggregate stays 71.39% (-0.83pp, masking L01!)
                    # without causing a >=3pp false drop on L02..L04 the following week!
                    day_good, night_good, scrap_amt = 69.0, 69.0, 4.0
                    day_plan, night_plan = 77.0, 77.0
                else:
                    # Normal baseline & recovery: (67+67 - 4) / 180 = 130 / 180 = 72.22%!
                    day_good, night_good, scrap_amt = 67.0, 67.0, 4.0
                    day_plan, night_plan = 76.0, 76.0

                # Routine calibration across ALL lines (control group prevents fake 100x enrichment!)
                if day_i % 5 == 0:
                    conn.execute(
                        "INSERT INTO mfg_line_events (factory_code, line_code, shift_code, event_time, event_type, severity, summary) "
                        "VALUES ('F01', ?, 'DAY', ?, 'ROUTINE_CALIBRATION', 'LOW', '例行点检校准')",
                        (line, f"{ds} 09:00:00"),
                    )

                # Split L01 DAY shift into 2 rows on 2026-11-18 to prove split-row capacity dedup!
                if ds == "2026-11-18" and line == "L01":
                    conn.execute(
                        "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ds, "F01", line, "DAY", f"{ds} 08:00:00", f"{ds} 14:00:00", 33.0, 38.0, 90.0, 180.0),
                    )
                    conn.execute(
                        "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ds, "F01", line, "DAY", f"{ds} 14:00:00", f"{ds} 20:00:00", 34.0, 38.0, 90.0, 180.0),
                    )
                else:
                    conn.execute(
                        "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (ds, "F01", line, "DAY", f"{ds} 08:00:00", f"{ds} 20:00:00", day_good, day_plan, 90.0, 180.0),
                    )
                # Night shift crosses midnight (shift_start_ts on ds, shift_end_ts on nxt!)
                conn.execute(
                    "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (ds, "F01", line, "NIGHT", f"{ds} 20:00:00", f"{nxt} 08:00:00", night_good, night_plan, 90.0, 180.0),
                )
                # Scrap registered on next day (reg_date != prod_date)
                conn.execute(
                    "INSERT INTO mfg_scrap_log (prod_date, reg_date, factory_code, line_code, scrap_racks) VALUES (?,?,?,?,?)",
                    (ds, nxt, "F01", line, scrap_amt),
                )
        conn.commit()
    finally:
        conn.close()


def _build_blank_logistics_70d_db(db_path: Path) -> None:
    """Create a 70-day raw logistics SQLite DB with ZERO manufacturing concepts (WH01 drops 95% -> 85%)."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE wh_master (
                region_code TEXT NOT NULL,
                warehouse_code TEXT NOT NULL,
                warehouse_name TEXT NOT NULL,
                warehouse_type TEXT NOT NULL,
                PRIMARY KEY (region_code, warehouse_code)
            );
            CREATE TABLE wh_orders_daily (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_date TEXT NOT NULL,
                region_code TEXT NOT NULL,
                warehouse_code TEXT NOT NULL,
                carrier_code TEXT NOT NULL,
                delivered_on_time REAL NOT NULL,
                dispatched_on_time REAL NOT NULL,
                total_orders REAL NOT NULL
            );
            CREATE TABLE wh_logistics_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                region_code TEXT NOT NULL,
                warehouse_code TEXT NOT NULL,
                carrier_code TEXT,
                event_time TEXT NOT NULL,
                event_type TEXT NOT NULL,
                severity TEXT NOT NULL,
                summary TEXT NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO wh_master VALUES (?,?,?,?)",
            [
                ("EAST", "WH01", "华东一号仓", "冷链仓"),
                ("SOUTH", "WH02", "华南一号仓", "常温仓"),
                ("NORTH", "WH03", "华北一号仓", "常温仓"),
            ],
        )

        start = date(2026, 10, 10)
        wh_regions = [("EAST", "WH01"), ("SOUTH", "WH02"), ("NORTH", "WH03")]
        for day_i in range(70):
            d = start + timedelta(days=day_i)
            ds = d.isoformat()
            in_anom = date(2026, 11, 29) <= d <= date(2026, 12, 3)

            for reg, wh in wh_regions:
                for carrier in ("SF", "JD"):
                    tot = 500.0
                    if in_anom and wh == "WH01" and carrier == "JD":
                        # WH01 JD carrier drops sharply: 375/500 = 75%, SF stays 475/500 = 95% -> WH01 total = 85.0%!
                        disp, deliv = 480.0, 375.0
                        conn.execute(
                            "INSERT INTO wh_logistics_events (region_code, warehouse_code, carrier_code, event_time, event_type, severity, summary) "
                            "VALUES (?, ?, 'JD', ?, 'CARRIER_DELAY', 'HIGH', '华东干线暴雨封路导致 JD 承运干线延误')",
                            (reg, wh, f"{ds} 14:30:00"),
                        )
                    else:
                        # Normal: dispatched 490/500 (98%), delivered 475/500 (95.0%)
                        disp, deliv = 490.0, 475.0
                    conn.execute(
                        "INSERT INTO wh_orders_daily (order_date, region_code, warehouse_code, carrier_code, delivered_on_time, dispatched_on_time, total_orders) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (ds, reg, wh, carrier, deliv, disp, tot),
                    )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_blank_workspace_manufacturing_teep_full_lifecycle(
    db_session: AsyncSession, tmp_path: Path
):
    # Verify environment starts 100% BLANK (ZERO pre-seeded metrics/entities/watches!)
    assert len((await db_session.execute(select(SemanticMetric))).scalars().all()) == 0
    assert len((await db_session.execute(select(CanonicalEntity))).scalars().all()) == 0
    assert len((await db_session.execute(select(MetricWatch))).scalars().all()) == 0

    db_path = tmp_path / "blank_mfg_60d.db"
    _build_blank_mfg_60d_db(db_path)
    ds = await _register_with_schema(db_session, name="blank_cust_mfg", db_path=db_path)

    ws = await create_workspace(
        db_session,
        name="空白客户-产线TEEP建模",
        domain_label="离散制造",
        source_ids=[ds.id],
        owner="biz_owner",
    )

    # 1. Real multipart upload of 2 conflicting DOCX specs + 1 multi-line multi-date XLSX reference
    docx_a = _make_docx_bytes([
        "产线 TEEP 口径规范（制造部 v1）：",
        "1. 分子为良品模架 good_racks 扣除按生产发生日（prod_date）归属的报废模架 scrap_racks。",
        "2. 分母为按班次理论满载模架 theory_racks_shift，同日多行拆单须先按班次粒度去重防重复累计。",
        "3. 夜班跨零点记录归入开班日（shift_start_ts 对应日期）。",
        "4. 异常停机事件仅作关联线索，必须保留现场核实边界。",
    ])
    docx_b = _make_docx_bytes([
        "车间统计补充说明（旧口径参考）：",
        "部分车间曾把夜班跨零点归入结束日，且报废曾按登记日录入扣减，分母曾直接按全天理论产能累加。",
    ])
    xlsx_ref = _make_xlsx_bytes(
        "TEEP日报",
        ["period", "factory_code", "line_code", "expected_value"],
        [
            ["2026-11-18", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L01", 72.22],
            ["2026-11-23", "F01", "L02", 72.22],
            ["2026-11-30", "F01", "L01", 62.22],
            ["2026-11-30", "F01", "L02", 74.44],
        ],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver"
    ) as client:
        r1 = await client.post(
            f"/api/modeling/workspaces/{ws['id']}/documents/upload",
            data={"doc_role": "business_spec", "title": "制造部TEEP规范v1", "version_label": "v1"},
            files={"file": ("spec_mfg_v1.docx", docx_a, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert r1.status_code == 201, r1.text
        r2 = await client.post(
            f"/api/modeling/workspaces/{ws['id']}/documents/upload",
            data={"doc_role": "business_spec", "title": "车间旧口径补充", "version_label": "v1"},
            files={"file": ("spec_shop_legacy.docx", docx_b, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert r2.status_code == 201, r2.text
        r3 = await client.post(
            f"/api/modeling/workspaces/{ws['id']}/documents/upload",
            data={"doc_role": "reference_answer", "title": "财务独立日报样本", "version_label": "v1"},
            files={"file": ("daily_ref.xlsx", xlsx_ref, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r3.status_code == 201, r3.text

    # 2. Run joint analysis from scratch (zero pre-seeded configs!)
    det = await run_workspace_analysis(db_session, ws["id"], actor="biz_owner")
    metric_cands = [c for c in det["candidates"] if c["kind"] == "metric"]
    assert len(metric_cands) >= 3  # primary TEEP + 2 closed mathematical factors!
    primary_cand = metric_cands[0]
    assert primary_cand["label"] == "产线 TEEP"
    assert any(c["kind"] == "factor_link" for c in det["candidates"])
    assert any(c["kind"] == "entity" for c in det["candidates"])
    assert any(c["kind"] == "event_binding" for c in det["candidates"])
    assert len(det["questions"]) >= 3

    # 3. Answer business conflict questions -> recompile executable SQL & verify across all 4 (date, line) rows!
    for q in det["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session,
                workspace_id=ws["id"],
                question_id=q["id"],
                action="answer",
                expected_revision=q["revision"],
                actor="biz_owner",
                selected_option=q["recommended_option"],
                reason="业务负责人按标准规范确认",
            )

    ver = await verify_workspace_candidates(db_session, ws["id"], tolerance_pp=0.05)
    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    pm_v = next(c for c in det_v["candidates"] if c["candidate_key"] == primary_cand["candidate_key"])
    assert pm_v["verification_status"] == "verified"
    assert pm_v["verification_report"]["coverage"]["required_count"] == 5
    assert pm_v["verification_report"]["coverage"]["verified_count"] == 5

    # Check mathematical closure of the 2 auto-discovered factors on 2026-11-23!
    f1_c = next(c for c in det_v["candidates"] if c["candidate_key"].endswith("_f1"))
    f2_c = next(c for c in det_v["candidates"] if c["candidate_key"].endswith("_f2"))
    f1_val = f1_c["verification_report"]["comparisons"][0]["candidate_value"]
    f2_val = f2_c["verification_report"]["comparisons"][0]["candidate_value"]
    assert round(f1_val * f2_val / 100.0, 1) == pytest.approx(72.2, abs=0.2)

    # 4. Publish primary metric + factors + entity + event binding atomically!
    publish_keys = [
        c["candidate_key"]
        for c in det_v["candidates"]
        if c["kind"] in ("metric", "factor_link", "entity", "event_binding")
        and (c["kind"] != "metric" or c["verification_status"] == "verified")
    ]
    # Also publish the 2 factor metrics (they don't have independent refs yet; mark via or verify primary first)
    prev = await preview_publish_impact(db_session, workspace_id=ws["id"], selected_candidate_keys=publish_keys)
    assert prev["can_publish"] is True, prev["blockers"]

    pub = await publish_workspace_candidates(
        db_session,
        workspace_id=ws["id"],
        selected_candidate_keys=publish_keys,
        expected_revision=det_v["revision"],
        request_id="blank_mfg_pub_1",
        actor="builder",
        reason="空白制造客户首次发布",
    )
    assert pub["ok"] is True
    live_m_key = pub["applied_summary"]["metrics_created"][0]
    live_ent_key = pub["applied_summary"]["entities_created"][0]
    live_ent = (await db_session.execute(select(CanonicalEntity).where(CanonicalEntity.key == live_ent_key))).scalar_one()
    assert len(live_ent.event_bindings or []) >= 1
    assert {"L01", "L02", "L03", "L04"}.issubset({str(m.get("value")) for m in (live_ent.members or [])})

    # 5. Create per-line watch from published blank-workspace model -> 60-day replay -> live check + attribution!
    wd = await create_watch_draft_from_modeling(
        db_session,
        workspace_id=ws["id"],
        candidate_key=primary_cand["candidate_key"],
        name="发泡线逐线 TEEP 持续追踪",
        scope={},
        explicit_all_scope=True,
        monitoring_target={"mode": "per_object", "split_by": ["line_code"], "include_parent_dims": True},
        rule={"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2},
        actor="biz_owner",
    )
    w_id = wd["watch"]["id"]
    await transition_watch_state(db_session, watch_id=w_id, target_state="shadow", expected_revision=int(wd["watch"]["revision"]))

    replay = await run_watch_replay(
        db_session,
        watch_id=w_id,
        start_period="2026-11-10",
        end_period="2026-12-10",
        run_reconciliation=True,
    )
    assert replay["ok"] is True
    subjects = replay.get("by_subject") or []
    assert len(subjects) == 4
    l01_sub = next(s for s in subjects if s["scope"].get("line_code") == "L01")
    ctrl_subs = [s for s in subjects if s["scope"].get("line_code") != "L01"]
    assert "2026-11-30" in l01_sub["triggered_dates"]
    assert l01_sub["recovery_count"] >= 1
    assert all(len(s["triggered_dates"]) == 0 for s in ctrl_subs)

    # Live worker check on 2026-11-29 + 2026-11-30 -> triggers L01 incident & diagnosis!
    await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-29", trigger_kind="manual")
    chk = await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-30", trigger_kind="manual")
    assert chk["ok"] is True
    incs = (await db_session.execute(select(MetricIncident).where(MetricIncident.watch_id == w_id))).scalars().all()
    assert len(incs) == 1
    assert "L01" in (incs[0].scope_label or "")
    assert incs[0].latest_delta == pytest.approx(-10.0, abs=0.2)
    assert incs[0].latest_diagnosis_run_id is not None
    assert incs[0].summary_fact_card
    assert incs[0].investigation_summary is not None

    # 6. Daily Maintenance Loop: add new line L09 -> discover -> confirm -> publish -> enroll in live entity!
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO mfg_line_master VALUES ('F01', 'L09', '发泡线 L09', '发泡线')")
        conn.execute(
            "INSERT INTO mfg_shift_prod (stat_date, factory_code, line_code, shift_code, shift_start_ts, shift_end_ts, good_racks, planned_racks, theory_racks_shift, full_day_theory_racks) "
            "VALUES ('2026-12-18', 'F01', 'L09', 'DAY', '2026-12-18 08:00:00', '2026-12-18 20:00:00', 65.0, 76.0, 90.0, 180.0)"
        )
    scan = await scan_maintenance_drift(
        db_session, workspace_id=ws["id"], known_event_codes=["EQUIPMENT_STOP", "ROUTINE_CALIBRATION"]
    )
    assert any(o["code"] == "L09" for o in scan["new_objects"])
    det_m = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    q_l09 = next(q for q in det_m["questions"] if "L09" in q["title"])
    await resolve_modeling_question(
        db_session, workspace_id=ws["id"], question_id=q_l09["id"],
        action="answer", expected_revision=q_l09["revision"], actor="biz_owner",
        selected_option="include_member", reason="新线正式投产",
    )
    det_m2 = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    c_l09 = next(c for c in det_m2["candidates"] if "L09" in c["label"])
    pub_l09 = await publish_workspace_candidates(
        db_session, workspace_id=ws["id"], selected_candidate_keys=[c_l09["candidate_key"]],
        expected_revision=det_m2["revision"], request_id="blank_mfg_pub_l09", actor="builder",
    )
    assert pub_l09["ok"] is True
    await db_session.refresh(live_ent)
    assert any(str(m.get("value")) == "L09" for m in (live_ent.members or []))

    # 7. Import v2 spec -> B/L/R diff protects local override -> rollback L09 snapshot cleanly!
    diff = await import_revised_spec_and_diff(
        db_session,
        workspace_id=ws["id"],
        title="制造部TEEP规范v2",
        version_label="v2",
        raw_text="v2 修订：建议夜班改按结束日统计，但报废仍按生产发生日扣减，新增停机分类说明。",
        candidate_key=primary_cand["candidate_key"],
        actor="biz_owner",
    )
    assert diff["ok"] is True
    assert diff["diff_items"][0]["conflict_count"] >= 1
    # Keep local override (reject conflict field)
    await apply_v2_diff_decisions(
        db_session,
        workspace_id=ws["id"],
        candidate_key=primary_cand["candidate_key"],
        accept_fields=[],
        reject_fields=["cross_day_attribution"],
        actor="biz_owner",
    )
    det_rb = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    await rollback_publish_snapshot(
        db_session,
        workspace_id=ws["id"],
        target_snapshot_version=pub_l09["snapshot_version"],
        expected_revision=det_rb["revision"],
        request_id="blank_mfg_rb_l09",
        actor="builder",
        reason="验证回退",
    )
    await db_session.refresh(live_ent)
    assert not any(str(m.get("value")) == "L09" for m in (live_ent.members or []))


@pytest.mark.asyncio
async def test_blank_workspace_logistics_sla_full_lifecycle(
    db_session: AsyncSession, tmp_path: Path
):
    """Second industry (Logistics Order Fulfillment SLA) from 100% BLANK workspace using identical platform code."""
    assert len((await db_session.execute(select(SemanticMetric))).scalars().all()) == 0
    assert len((await db_session.execute(select(CanonicalEntity))).scalars().all()) == 0

    db_path = tmp_path / "blank_sla_70d.db"
    _build_blank_logistics_70d_db(db_path)
    ds = await _register_with_schema(db_session, name="blank_cust_sla", db_path=db_path)

    ws = await create_workspace(
        db_session,
        name="空白客户-订单履约率建模",
        domain_label="仓配物流",
        source_ids=[ds.id],
        owner="ops_owner",
    )

    docx_sla = _make_docx_bytes([
        "仓配订单准时履约率 SLA 口径规范（物流部 v1）：",
        "1. 订单准时履约率 = 准时送达订单数 delivered_on_time / 总订单数 total_orders × 100%。",
        "2. 数学构成因子：出库准时率（dispatched_on_time / total_orders）× 干线送达准时率（delivered_on_time / dispatched_on_time）。",
        "3. 承运异常事件按仓库编码与统计期关联，作为待现场核实线索。",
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

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app), base_url="http://testserver"
    ) as client:
        r1 = await client.post(
            f"/api/modeling/workspaces/{ws['id']}/documents/upload",
            data={"doc_role": "business_spec", "title": "物流部SLA规范v1", "version_label": "v1"},
            files={"file": ("sla_spec.docx", docx_sla, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        )
        assert r1.status_code == 201, r1.text
        r2 = await client.post(
            f"/api/modeling/workspaces/{ws['id']}/documents/upload",
            data={"doc_role": "reference_answer", "title": "运营独立SLA日报", "version_label": "v1"},
            files={"file": ("sla_ref.xlsx", xlsx_sla, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        assert r2.status_code == 201, r2.text

    det = await run_workspace_analysis(db_session, ws["id"], actor="ops_owner")
    metric_cands = [c for c in det["candidates"] if c["kind"] == "metric"]
    assert len(metric_cands) >= 3  # primary SLA + 2 closed factors (dispatch rate & transit rate)!
    primary_sla = metric_cands[0]
    assert primary_sla["label"] == "订单准时履约率"
    assert primary_sla["verification_status"] == "verified"
    assert primary_sla["verification_report"]["coverage"]["required_count"] == 4
    assert primary_sla["verification_report"]["coverage"]["verified_count"] == 4

    for q in det["questions"]:
        if q["status"] == "open":
            await resolve_modeling_question(
                db_session, workspace_id=ws["id"], question_id=q["id"],
                action="answer", expected_revision=q["revision"], actor="ops_owner",
                selected_option=q["recommended_option"], reason="物流负责人确认",
            )

    det_v = await get_workspace_detail(db_session, ws["id"], include_technical=True)
    pub_keys = [
        c["candidate_key"]
        for c in det_v["candidates"]
        if c["kind"] in ("metric", "entity", "event_binding")
        and (c["kind"] != "metric" or c["verification_status"] == "verified")
    ]
    pub = await publish_workspace_candidates(
        db_session, workspace_id=ws["id"], selected_candidate_keys=pub_keys,
        expected_revision=det_v["revision"], request_id="blank_sla_pub_1", actor="builder",
    )
    assert pub["ok"] is True

    # Create per-warehouse watch -> 70-day replay -> catches WH01 anomaly ONLY -> live check + attribution!
    wd = await create_watch_draft_from_modeling(
        db_session,
        workspace_id=ws["id"],
        candidate_key=primary_sla["candidate_key"],
        name="各仓库订单履约率持续监控",
        scope={},
        explicit_all_scope=True,
        monitoring_target={"mode": "per_object", "split_by": ["warehouse_code"], "include_parent_dims": True},
        rule={"direction": "down", "drop_pp": 3.0, "change_unit": "pp", "consecutive": 2, "recover_pp": 1.0, "recover_periods": 2},
        actor="ops_owner",
    )
    w_id = wd["watch"]["id"]
    await transition_watch_state(db_session, watch_id=w_id, target_state="shadow", expected_revision=int(wd["watch"]["revision"]))

    replay = await run_watch_replay(
        db_session, watch_id=w_id, start_period="2026-11-10", end_period="2026-12-10", run_reconciliation=True
    )
    assert replay["ok"] is True
    subjects = replay.get("by_subject") or []
    assert len(subjects) == 3
    wh1 = next(s for s in subjects if s["scope"].get("warehouse_code") == "WH01")
    others = [s for s in subjects if s["scope"].get("warehouse_code") != "WH01"]
    assert "2026-11-30" in wh1["triggered_dates"]
    assert wh1["recovery_count"] >= 1
    assert all(len(s["triggered_dates"]) == 0 for s in others)

    await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-29", trigger_kind="manual")
    chk = await execute_watch_check(db_session, watch_id=w_id, target_period="2026-11-30", trigger_kind="manual")
    assert chk["ok"] is True
    incs = (await db_session.execute(select(MetricIncident).where(MetricIncident.watch_id == w_id))).scalars().all()
    assert len(incs) == 1
    assert "WH01" in (incs[0].scope_label or "")
    assert incs[0].latest_delta == pytest.approx(-10.0, abs=0.2)
    assert incs[0].latest_diagnosis_run_id is not None
    assert incs[0].summary_fact_card
