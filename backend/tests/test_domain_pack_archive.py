"""Unseen archive workflow. No registered schemas, fixture formulas or live seeds."""
from datetime import date, timedelta
import sqlite3

import pytest
from sqlalchemy import select

from app.db.models_monitoring import MetricObservation
from app.modeling.analyzer import (
    add_source_document, create_workspace, get_workspace_detail,
    save_workspace_field_mappings, update_workspace_settings,
)
from app.modeling.publisher import create_watch_draft_from_modeling, publish_workspace_candidates
from app.modeling.questions import resolve_modeling_question
from app.modeling.verifier import verify_workspace_candidates
from app.monitoring.store import transition_watch_state
from app.monitoring.worker import execute_watch_check
from tests.appdb import isolated_sqlite_app_db
from tests.test_modeling_reconciliation_regressions import _register_with_schema


ARCHIVE = {
    "id": "archival", "title": "馆藏编目", "version": 1,
    "period_terms": {"calendar_lookup": ["归档月历"]},
    "period_prompt": "编目成果如何归期？",
    "metric_names": {"入藏率": "馆藏入藏率"},
    "roles": {"numerator": ["indexed"], "denominator": ["catalogued"]},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["x", "quill"])
async def test_archive_new_pack_and_complete_customer_rename(tmp_path, prefix):
    path = tmp_path / f"{prefix}.sqlite"
    fact, days, d, group, unit, part, n, den, source, target, owner = [f"{prefix}{i}" for i in range(11)]
    refs = []
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE {fact}({d} TEXT, {group} TEXT, {unit} TEXT, {part} TEXT, {n} REAL, {den} REAL)")
        conn.execute(f"CREATE TABLE {days}({source} TEXT, {target} TEXT, {owner} TEXT)")
        for i in range(20):
            origin = date(2026, 12, 21) + timedelta(days=i)
            for region, offset in [("A", 1), ("B", 2)]:
                when = (origin + timedelta(days=offset)).isoformat()
                conn.execute(f"INSERT INTO {days} VALUES(?,?,?)", (origin.isoformat(), when, region))
                quantity = (83 if region == "A" else 64) - (10 if i >= 14 else 0)
                for piece, count in [("p", 20), ("q", quantity - 20)]:
                    conn.execute(f"INSERT INTO {fact} VALUES(?,?,?,?,?,?)", (origin.isoformat(), region, "01", piece, count, 50))
                if i in (7, 14):
                    refs.append({"period": when, group: region, unit: "01", "expected_value": quantity})
    async with isolated_sqlite_app_db(tmp_path) as session:
        ds = await _register_with_schema(session, name="catalog", db_path=path)
        ws = await create_workspace(session, name="馆藏", source_ids=[ds.id], owner="builder")
        wid = ws["id"]
        await update_workspace_settings(session, wid, business_settings={"domain_pack": ARCHIVE}, actor="builder")
        await add_source_document(session, workspace_id=wid, title="年度口径", actor="builder",
                                  raw_text="入藏率按归档月历核算。馆藏编目完成数除以应完成数。")
        await add_source_document(session, workspace_id=wid, title="独立台账", actor="reviewer", doc_role="reference_answer",
                                  raw_text="仅用于对账。工厂夜班按交班日统计。",
                                  structured_tables=[{"sheet": "登记", "columns": list(refs[0]), "rows": refs}])
        roles = {
            "fact_table_name": fact, "date_column": d, "parent_object_column": group, "object_column": unit,
            "subgrain_column": part, "numerator_column": n, "denominator_column": den,
            "denominator_is_capacity_ceiling": False, "calendar_table": days, "calendar_date_column": source,
            "calendar_period_column": target, "calendar_scope_columns": {group: owner},
        }
        detail = await save_workspace_field_mappings(session, wid, column_roles=roles, actor="builder")
        assert detail["last_analysis_summary"]["selected_pack"]["id"] == "archival"
        assert not any(s in q["title"] for s in ("工厂", "夜班", "订单") for q in detail["questions"])
        grouping = next(q for q in detail["questions"] if q["title"] == ARCHIVE["period_prompt"])
        assert grouping["provenance"][0]["excerpt"] == "入藏率按归档月历核算"
        assert grouping["recommended_option"] == "factory_calendar"
        for q in detail["questions"]:
            if q["status"] == "open":
                await resolve_modeling_question(session, workspace_id=wid, question_id=q["id"], expected_revision=q["revision"],
                                               action="answer", selected_option=q["recommended_option"], actor="reviewer")
        await verify_workspace_candidates(session, wid)
        detail = await get_workspace_detail(session, wid)
        metric = next(c for c in detail["candidates"] if c["kind"] == "metric")
        assert metric["label"] == "馆藏入藏率"
        assert metric["verification_status"] == "verified", metric["verification_report"]
        key = metric["candidate_key"]
        published = await publish_workspace_candidates(session, workspace_id=wid, selected_candidate_keys=[key],
            expected_revision=detail["revision"], request_id="archive-v1", actor="builder")
        assert published["ok"]
        draft = await create_watch_draft_from_modeling(session, workspace_id=wid, candidate_key=key,
            name="馆藏编目", scope={group: "A", unit: "01"}, explicit_all_scope=False, actor="reviewer")
        watch = draft["watch"]
        await transition_watch_state(session, watch_id=watch["id"], target_state="shadow", expected_revision=watch["revision"])
        await execute_watch_check(session, watch_id=watch["id"], target_period="2027-01-05", trigger_kind="manual")
        observed = (await session.execute(select(MetricObservation).where(
            MetricObservation.watch_id == watch["id"], MetricObservation.period_end == "2027-01-05"))).scalar_one()
        assert observed.metric_value == pytest.approx(73)
        assert observed.gate_status != "blocked"
        await save_workspace_field_mappings(session, wid, column_roles={**roles, "denominator_is_capacity_ceiling": True},
                                            actor="builder", reanalyze=False)
        await verify_workspace_candidates(session, wid)
        detail = await get_workspace_detail(session, wid)
        metric = next(c for c in detail["candidates"] if c["kind"] == "metric")
        assert metric["verification_status"] == "unverified"
