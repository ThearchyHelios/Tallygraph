"""Use the business name of a modeled ratio without releasing physical table names."""
from io import BytesIO

from openpyxl import Workbook
import pytest
from sqlalchemy import select

from app.chat.definitions import directory
from app.chat.metric_choice import choose
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate, ModelingWorkspace
from app.monitoring.watch_definition import watch_definition
from tests.test_measure_journeys import api
from tests.test_modeling_onboarding import XLSX_MIME, iso_env  # noqa: F401

SCENES = [
    ("门店销售达成率", "sales_log"),
    ("预约履约率", "visit_records"),
    ("续订率", "subscription_log"),
]


async def publish_ratio(env, title, sheet, source="east", *, domain_label="", description=""):
    db, client, _ = env
    book = Workbook()
    book.active.title = sheet
    book.active.append(["biz_date", "branch", "amount", "goal"])
    book.active.append(["2026-04-08", "S1", 77, 100])
    book.active.append(["2026-04-15", "S1", 120, 100])
    data = BytesIO()
    book.save(data)
    uploaded = await api(client, "POST", "/api/datasources/upload", data={"name": source},
                         files={"file": ("business.xlsx", data.getvalue(), XLSX_MIME)})
    ws = await api(client, "POST", "/api/modeling/workspaces", json={
        "name": title, "source_ids": [uploaded["source"]["id"]], "save_description_as_spec": True,
        "domain_label": domain_label,
        "description": description or title + "按日核对实际完成量与计划数量的比值。",
    })
    path = "/api/modeling/workspaces/" + ws["id"]
    rows = [{"period": p, "expected_value": v} for p, v in (("2026-04-08", 77), ("2026-04-15", 120))]
    await api(client, "POST", path + "/documents", json={
        "title": "业务台账", "doc_role": "reference_answer", "raw_text": "两日核对",
        "structured_tables": [{"sheet": "台账", "columns": list(rows[0]), "rows": rows}],
    })
    info = await api(client, "PUT", path + "/field-mappings", json={
        "fact_table_name": sheet, "metric_kind": "ratio", "numerator_column": "amount", "denominator_column": "goal",
        "date_column": "biz_date", "object_column": "branch", "ratio_policy": "unbounded",
    })
    candidate, = [c for c in info["candidates"] if c["kind"] == "metric"]
    await api(client, "POST", path + "/verify", json={})
    info = await api(client, "GET", path)
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [candidate["candidate_key"]],
        "request_id": ws["id"],
    })
    metric = await db.scalar(select(SemanticMetric).where(SemanticMetric.owner_workspace_id == ws["id"]))
    return metric


@pytest.mark.parametrize("title,sheet", SCENES)
async def test_ratio_is_visible_to_directory_question_and_watch(iso_env, title, sheet):
    db, _, _ = iso_env
    metric = await publish_ratio(iso_env, title, sheet)
    assert metric.name == title
    entry, = await directory(db, [])
    assert entry.name == title and entry.metric.id == metric.id
    selected = await choose(db, "4 月 15 日" + title + "是多少", [])
    assert selected.metric.id == metric.id and selected.metric.name == title
    assert (await watch_definition(db, entry.ref))["metric_key"] == metric.key


async def test_explicit_domain_and_named_guide_still_apply(iso_env):
    retail = await publish_ratio(iso_env, "销售统计", "sales_log", domain_label="华东门店")
    assert retail.name == "华东门店 核心指标"
    orders = await publish_ratio(iso_env, "发货复核", "orders_log", "west",
                                 description="发货复核要求按日计算订单准时履约率。")
    assert orders.name == "订单准时履约率"


async def test_older_ratio_uses_its_own_business_name_without_changing_its_identity(iso_env):
    db, _, _ = iso_env
    title = "门店销售达成率"
    metric = await publish_ratio(iso_env, title, "sales_log")
    original = "sales_log 核心指标"
    metric.name = original
    await db.commit()
    before = (metric.id, metric.key, metric.version, metric.source_id)
    entry, = await directory(db, [])
    assert entry.name == title and entry.revision == (metric.id, metric.version)
    assert entry.metric.source_id == metric.source_id
    assert (await watch_definition(db, entry.ref))["name"] == title
    selected = await choose(db, title + "是多少", [])
    assert selected.metric.name == title and selected.metric.id == metric.id
    assert not db.dirty
    await db.refresh(metric)
    assert (metric.id, metric.key, metric.version, metric.source_id) == before and metric.name == original

    candidate = await db.scalar(select(ModelingCandidate).where(ModelingCandidate.target_ref == metric.key))
    workspace = await db.get(ModelingWorkspace, metric.owner_workspace_id)
    baseline = candidate.baseline_payload
    candidate.baseline_payload = {**baseline, "technical": {**baseline["technical"], "source_id": "different"}}
    await db.commit()
    assert not await directory(db, [])
    candidate.baseline_payload = baseline
    workspace.name = "secret_token"
    await db.commit()
    assert not await directory(db, [])
    workspace.name = title
    metric.owner_workspace_id = None
    await db.commit()
    assert not await directory(db, [])
    metric.owner_workspace_id = workspace.id
    metric.name = "different_table 核心指标"
    await db.commit()
    assert not await directory(db, [])


async def test_two_old_publications_with_the_same_title_keep_distinct_sources(iso_env):
    db, _, _ = iso_env
    title = "达成率"
    east = await publish_ratio(iso_env, title, "sales_log")
    west = await publish_ratio(iso_env, title, "orders_log", "west")
    for row in (east, west):
        row.name = row.table_name + " 核心指标"
    await db.commit()
    entries = await directory(db, [])
    assert len(entries) == 2 and len({e.ref for e in entries}) == 2
    assert {e.label for e in entries} == {"east", "west"}
    answer = await choose(db, title + "是多少", [])
    assert not answer.metric
    assert set(answer.candidates) == {(m.id, m.version) for m in (east, west)}
    assert (await choose(db, title + "是多少", [west.source_id])).metric.id == west.id

    # A mismatched ownership hint cannot borrow the other publication's name.
    east.owner_workspace_id = west.owner_workspace_id
    await db.commit()
    remaining, = await directory(db, [])
    assert remaining.metric.id == west.id
    assert not await directory(db, [east.source_id])
