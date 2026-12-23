"""Read the definitions a business user sees without exposing query text or data values."""
from copy import deepcopy
from json import dumps

import pytest

from app.data import catalog
from app.data.semantic_metrics import create_metric, get_metric
from app.db.models import DataSource, Workflow, WorkflowVersion
from app.ledger.business_definition import metric_definition, published_definition, safe_text
from app.ledger.descriptor import caliber_descriptor
from tests import binding_samples as bindings
from tests.test_attribution_plans import prepare
from tests.test_chat_definition_choice import statement
from tests.test_modeling_onboarding import iso_env  # noqa: F401


def verified(value):
    return {"source": "human", "status": "confirmed", "value": value}


async def source(session):
    ds = DataSource(name="业务台账", kind="sqlite", readonly=True, enabled=True)
    session.add(ds)
    await session.flush()
    await catalog.write_entry(session, ds.id, "facts", {
        "grain": verified("每笔业务一条记录"), "label": verified("汇总台账"),
        "valid_filter": verified("eligible = 1"),
        "business_date": verified({"column": "biz_day", "rule": "按入账日", "timezone": "Asia/Shanghai"}),
        "columns": {name: {"label": verified(label)} for name, label in [
            ("amount", "实收金额"), ("visitor", "在读学员"), ("minutes", "响应时长"), ("area", "所属地区"),
        ]},
    }, if_version=0, actor="catalog_writer")
    return ds


async def published(session, graph, card_id="card"):
    workflow = Workflow(name="月度复核", published_version=4, status="published", published_by="release_author")
    session.add(workflow)
    await session.flush()
    session.add(WorkflowVersion(workflow_id=workflow.id, version=4, graph=graph, level="published"))
    await session.commit()
    desc = await caliber_descriptor(session, workflow.id, 4, card_id)
    assert desc
    return desc


@pytest.mark.parametrize("title,formula,subject,calculation,unit", [
    ("零售收入", "SUM(amount)", "实收金额", "求和", "元"),
    ("在线学员", "COUNT(DISTINCT visitor)", "在读学员", "去重计数", "人"),
    ("客服响应时间", "AVG(minutes)", "响应时长", "算术平均值", "分钟"),
])
async def test_independent_and_issued_meanings_show_the_actual_difference(
    iso_env, title, formula, subject, calculation, unit,
):
    session, _, _ = iso_env
    ds = await source(session)
    metric, _ = await create_metric(session, dict(
        key="tracked", name=title, description="用于月报核对", source_id=ds.id, table_name="facts", unit=unit,
        sql_expression=formula, date_column="biz_day", filter_sql="(eligible=1)", default_time_grain="month",
        dimensions=[{"key": "area", "column": "area"}],
    ), actor="definition_writer")
    graph = statement(title, formula, "db_query__" + ds.name, table="facts", column="biz_day")
    before = deepcopy(graph)
    desc = await published(session, graph)
    live = await metric_definition(session, metric)
    pinned = await published_definition(session, desc, graph, "actual")
    assert graph == before
    for meaning in (live, pinned):
        assert meaning["calculation"] == calculation
        assert meaning["subject"] == subject
        assert meaning["source"] == ds.name
        assert meaning["name"] == title
        assert not meaning["owner"]
        prose = dumps(meaning, ensure_ascii=False)
        assert all(s not in prose for s in ("facts", "eligible", "biz_day", "input.", "db_query", "SELECT", "visitor"))
    assert live["definition"] == "用于月报核对"
    assert live["inclusion"] == "仅计入目录确认的有效记录"
    assert live["grain"] == "按月" and live["date_basis"] == "按入账日"
    assert live["unit"] == unit and live["dimensions"] == ["所属地区"]
    assert live["version"] == "1" and live["kind"] == "metric"
    assert "默认" in live["calendar"] and "Asia/Shanghai" in live["calendar"] and "00:00" in live["calendar"]
    assert "默认" in "".join(live["notes"])
    assert pinned["inclusion"] == "含撤销记录"
    assert pinned["grain"] == "按业务日或自然月" and pinned["date_basis"] == "按记账日"
    assert pinned["version"] == "4" and pinned["kind"] == "published"
    assert "Asia/Shanghai" in pinned["calendar"] and "默认" not in pinned["calendar"]
    assert "固定" in "".join(pinned["notes"])


async def test_unconfirmed_notes_changed_filter_and_hidden_fields(iso_env):
    session, _, _ = iso_env
    ds = await source(session)
    row, _ = await create_metric(session, dict(
        key="custom", name="门店实收", description="SELECT amount FROM facts", source_id=ds.id,
        table_name="facts", sql_expression="SUM(amount)", date_column="settled_at",
        dimensions=[{"key": "store_id", "column": "store_id"}],
    ))
    first = await metric_definition(session, row)
    assert first["inclusion"] == "全部记录"
    assert first["date_basis"] == first["definition"] == "" and first["dimensions"] == []
    row.filter_sql = "eligible = 1 AND store_id = 'private-code'"
    row.description = "符合 private-code 条件"
    changed = await metric_definition(session, row)
    assert not changed["inclusion"] and changed["notes"]
    assert "private-code" not in str(changed)
    ds.options = {"mask_columns": ["amount"]}
    protected = await metric_definition(session, row)
    assert not protected["subject"] and not protected["calculation"]
    assert "实收金额" not in str(protected)


async def test_only_implemented_published_rules_and_explicit_owner_are_shown(iso_env):
    session, _, _ = iso_env
    ds = await source(session)
    graph = bindings.graph(values=bindings.NEW, source=ds.name)
    item = graph["nodes"][2]["data"]["config"]["metrics"][1]
    item["definition"].update(owner="财务复核组", scope="签约门店", exclusions=["测试单", "hidden_parameter"])
    item["params"] = {"private": "hidden_parameter"}
    desc = await published(session, graph)
    out = await published_definition(session, desc, graph, "m2")
    assert out["date_basis"] == "按支付时间" and out["inclusion"] == "排除全额退款"
    assert out["definition"] == "销售额按业务口径统计" and out["owner"] == "财务复核组"
    assert "签约门店" in "".join(out["notes"]) and "不包含测试单" in "".join(out["notes"])
    assert out["calculation"] == "求和"
    assert all(word not in str(out) for word in ("hidden_parameter", "refund_state", "full_refund", "release_author"))
    item["time_role"] = "order_time"
    assert not (await published_definition(session, desc, graph, "m2"))["date_basis"]


@pytest.mark.parametrize("variant", ["disabled", "unbound", "protected", "invalid"])
async def test_do_not_treat_unconfirmed_or_unbound_time_as_business_evidence(iso_env, variant):
    session, _, _ = iso_env
    ds = await source(session)
    graph = statement("门店收入", "SUM(amount)", "db_query__" + ds.name, table="facts", column="biz_day")
    meaning = graph["nodes"][2]["data"]["config"]["metrics"][0]["semantic"]
    if variant == "disabled":
        meaning["enabled"] = False
    elif variant == "unbound":
        meaning["time"]["start"] = "unused"
    elif variant == "protected":
        ds.options = {"mask_columns": ["amount"]}
    else:
        meaning["time"]["description"] = "{{ input.private }}"
    desc = await published(session, graph)
    shown = await published_definition(session, desc, graph, "actual")
    assert not shown["date_basis"] and "private" not in str(shown)
    if variant != "invalid":
        assert not shown["inclusion"]
        assert not shown["calendar"]


@pytest.mark.parametrize("name,kind,unit,phrase", [
    ("门店收入", "sum", "元", "合计"), ("订阅月活", "distinct_count", "人", "去重"),
    ("客服评分", "weighted_average", "分", "加权平均"),
])
async def test_published_model_uses_the_measured_rule_not_template_text(iso_env, name, kind, unit, phrase):
    session, client, _ = iso_env
    key, _ = await prepare(client, name, kind, unit)
    result = await metric_definition(session, await get_metric(session, key))
    assert phrase in result["calculation"]
    assert result["date_basis"] == "按确认的业务日期"
    assert result["grain"] == "按月"
    assert all(s not in str(result) for s in ("rows_table", "weight_qty", "SELECT", "biz_date", "visitor"))


@pytest.mark.parametrize("value", ["SUM(amount)", "db_query__raw", "SELECT * FROM t", "{{ input.owner }}",
                                    "http://internal", "password=test", "owner.login", {"value": "敏感值"}])
def test_technical_names_do_not_become_public_labels(value):
    assert safe_text(value) == ""


async def test_promoted_definition_stays_on_the_issued_calculation_and_catalog_date(iso_env):
    from app.data.semantic_interchange import promote_metric_to_caliber
    from app.data.semantic_metrics import update_metric

    session, _, _ = iso_env
    ds = await source(session)
    original, _ = await create_metric(session, dict(
        key="amount_paid", name="零售收入", unit="元", source_id=ds.id, table_name="facts",
        date_column="biz_day", filter_sql="eligible = 1", sql_expression="SUM(amount)",
        dimensions=[{"key": "region", "label": "所属地区", "column": "area"}],
    ))
    graph = (await promote_metric_to_caliber(session, original))["caliber_draft"]["graph_draft"]
    desc = await published(session, graph, "caliber")
    await update_metric(session, original.id, {"sql_expression": "AVG(amount)", "filter_sql": ""})
    pinned = await published_definition(session, desc, graph, original.key)
    assert pinned["calculation"] == "求和"
    assert pinned["date_basis"] == "按入账日"
    assert pinned["inclusion"] == "仅计入目录确认的有效记录"
    assert pinned["dimensions"] == ["所属地区"]
    assert pinned["version"] == "4"
    assert pinned["grain"] == ""  # Published form supplies a range, with no asserted default grouping.
    assert pinned["calendar"] == ""


async def test_unconfirmed_catalog_and_custom_expressions_remain_unexplained(iso_env):
    session, _, _ = iso_env
    ds = await source(session)
    await catalog.write_entry(session, ds.id, "facts", {
        "valid_filter": {"source": "llm", "status": "proposed", "value": "eligible = 1"},
        "columns": {"visitor": {"label": {"source": "llm", "status": "proposed", "value": "待定会员"}}},
    }, if_version=1, actor="reviewer")
    row, _ = await create_metric(session, dict(
        key="unknown", name="活跃人数", source_id=ds.id, table_name="facts", filter_sql="eligible = 1",
        sql_expression="COUNT(DISTINCT visitor)", date_column="biz_day",
    ))
    out = await metric_definition(session, row)
    assert out["subject"] == out["inclusion"] == out["date_basis"] == ""
    row.filter_sql = ""
    row.sql_expression = "SUM(CASE WHEN eligible = 1 THEN amount ELSE 0 END)"
    opaque = await metric_definition(session, row)
    assert opaque["calculation"] == opaque["inclusion"] == ""


@pytest.mark.parametrize("name,kind,unit,timezone,cutoff", [
    ("门店收入", "sum", "元", "America/Los_Angeles", 2),
    ("订阅月活", "distinct_count", "人", "Asia/Shanghai", 6),
    ("客服评分", "weighted_average", "分", "Europe/Berlin", 4),
])
async def test_published_and_default_calendars_describe_question_dates(iso_env, name, kind, unit, timezone, cutoff):
    from sqlalchemy import select
    from app.db.models_modeling import ModelingPublishSnapshot
    from tests.test_measure_journeys import api, fields, workspace

    session, client, _ = iso_env
    base = await workspace(client, name)
    await api(client, "PATCH", base, json={"business_settings": {
        "domain_pack": "generic", "timezone": timezone, "business_day_cutoff_hour": cutoff,
    }})
    info = await api(client, "PUT", base + "/field-mappings", json=fields(kind, unit))
    candidate, = [c for c in info["candidates"] if c["kind"] == "metric"]
    key = candidate["candidate_key"]
    await api(client, "POST", base + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [key], "request_id": "calendar",
    })
    metric = await get_metric(session, key)
    metric.description = "按 " + ("visitor" if kind == "distinct_count" else "amount") + " 核算"
    result = await metric_definition(session, metric)
    assert timezone in result["calendar"] and f"{cutoff:02d}:00" in result["calendar"]
    assert "提问" in result["calendar"] and "当地" in result["calendar"] and "默认" not in result["calendar"]
    assert "visitor" not in str(result) and "amount" not in str(result)
    # Invalid stored calendar data cannot quietly become the system default.
    snapshot = await session.scalar(select(ModelingPublishSnapshot).filter_by(workspace_id=metric.owner_workspace_id))
    for bad in ({"timezone": "No/SuchZone"}, {"business_day_cutoff_hour": 24}, {"business_day_cutoff_hour": "bad"}):
        snapshot.applied_summary = {"effective_business_settings": bad}
        await session.flush()
        invalid = await metric_definition(session, metric)
        assert invalid["calendar"] == "" and "切日" in "".join(invalid["notes"])


@pytest.mark.parametrize("zone,periods,expected", [
    ("America/Los_Angeles", ["day"], True),
    ("Europe/Berlin", ["month"], False),
    ("Invalid/Zone", ["day"], False),
])
async def test_issued_date_labels_follow_only_supported_calendar_bindings(iso_env, zone, periods, expected):
    session, _, _ = iso_env
    ds = await source(session)
    graph = statement("响应时长", "AVG(minutes)", "db_query__" + ds.name, table="facts", column="biz_day")
    time = graph["nodes"][2]["data"]["config"]["metrics"][0]["semantic"]["time"]
    time.update(timezone=zone, periods=periods)
    desc = await published(session, graph)
    result = await published_definition(session, desc, graph, "actual")
    if expected:
        assert zone in result["calendar"] and "00:00" in result["calendar"] and "当地" in result["calendar"]
    else:
        assert result["calendar"] == ""
