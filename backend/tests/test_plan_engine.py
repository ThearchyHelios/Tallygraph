"""Reproduce plans with an uploaded workbook, field selectors and published indicators."""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.api import deps
from app.db.models_metrics import SemanticMetric
from app.monitoring.plan_engine import evaluate_plan, validate_plan
from app.monitoring.plan_math import PlanIssue, Reading, formula_result
from tests.test_attribution_plans import prepare
from tests.test_measure_journeys import api, fields
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def additional(client, source_id, title, kind, unit):
    workspace = await api(client, "POST", "/api/modeling/workspaces", json={"name": title})
    path = "/api/modeling/workspaces/" + workspace["id"]
    await api(client, "PATCH", path, json={"source_ids": [source_id],
                                          "business_settings": {"domain_pack": "generic"}})
    await api(client, "POST", path + "/documents", json={"title": title, "raw_text": title + "按业务日统计。"})
    info = await api(client, "PUT", path + "/field-mappings", json=fields(kind, unit))
    metric, = [c for c in info["candidates"] if c["kind"] == "metric"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [key], "request_id": title,
    })
    return key


async def run(session, key, nodes, **overrides):
    options = dict(metric_key=key, draft={"title": "营业复查", "nodes": nodes},
                   base_period="2026-04", target_period="2026-05", scope={}, principal=deps.current_principal())
    result = await evaluate_plan(session, **{**options, **overrides})
    assert "SELECT " not in str(result)
    return result


async def retail(session, client):
    total, _ = await prepare(client, "门店营业额", "sum", "元")
    source_id = await session.scalar(select(SemanticMetric.source_id).where(SemanticMetric.key == total))
    count = await additional(client, source_id, "支付单量", "count", "单")
    average = await additional(client, source_id, "平均交易金额", "average", "元/单")
    return total, count, average


async def test_retail_two_levels_follow_the_selected_operand_and_verify_both_periods(iso_env):
    session, client, _ = iso_env
    total, count, average = await retail(session, client)
    nodes = [
        # Editing can leave a child physically before the parent in the flat document.
        dict(id="areas", parent_id="sales", kind="dimension", label="客单价分区", metric_key=average,
             dimension="region"),
        dict(id="sales", kind="formula", label="成交量与客单价", operation="product", operands=[count, average]),
        dict(id="manual", parent_id="areas", kind="investigation", label="检查优惠记录", condition="drop",
             threshold=6),
        dict(id="discount", parent_id="areas", kind="hypothesis", label="成交量减少", evidence_key=count,
             evidence_direction="drop", countercheck="检查是否为单价变化。"),
    ]
    result = await run(session, total, nodes)
    assert result["status"] == "passed", result
    equation, groups, manual, evidence = result["results"]
    assert (result["base_value"], result["target_value"]) == (48, 40)
    assert [x["contribution"] for x in equation["contributions"]] == [13, -21]
    assert groups["slices"][0]["member"] == "B" and not groups["closure_verified"]
    assert manual["status"] == "pending" and manual["metric_key"] == average
    assert evidence["signal"] == "opposes" and evidence["status"] == "pending"
    assert "人工排查反例" in evidence["details"][1]
    # A real branch receives a different result; other branches must not be included.
    scoped = await run(session, total, nodes, scope={"region": "A"})
    assert scoped["base_value"] == scoped["target_value"] == 24
    assert scoped["results"][0]["status"] == "verified"
    assert scoped["results"][1]["status"] == "blocked"  # already pinned
    assert [r["status"] for r in scoped["results"][2:]] == ["skipped", "skipped"]


@pytest.mark.parametrize("name,kind,unit,values,additive", [
    ("门店营业额", "sum", "元", [48, 40], True),
    ("订阅月活", "distinct_count", "人", [2, 3], False),
    ("客服评分", "weighted_average", "分", [236 / 12, 424 / 50], False),
])
async def test_membership_and_feedback_cannot_be_summed_across_regions(iso_env, name, kind, unit, values, additive):
    session, client, _ = iso_env
    key, draft = await prepare(client, name, kind, unit)
    assert not await validate_plan(session, metric_key=key, draft=draft, principal=deps.current_principal())
    result = await run(session, key, draft["nodes"])
    assert result["status"] == "passed", result
    assert result["unit"] == unit
    assert [result["base_value"], result["target_value"]] == pytest.approx(values)
    assert result["trust_level"] == "verified_trusted"
    first, second = result["results"]
    assert first["closure_verified"] is additive
    assert second["status"] == "pending" and second["signal"] == "unknown"
    if additive:
        assert sum(item["contribution"] for item in first["slices"]) == -8
    else:
        assert all(item["contribution"] is None for item in first["slices"])
    if kind == "distinct_count":
        assert sum(row["target_value"] for row in first["slices"]) == 4
    # This investigation should never start if the parent criterion did not fire.
    draft["nodes"][0].update(condition="drop", threshold=1000)
    skipped = await run(session, key, draft["nodes"])
    assert all(r["status"] == "skipped" for r in skipped["results"])


def read(key, x, y, unit="元"):
    return Reading(key, key, unit, Decimal(str(x)), Decimal(str(y)))


@pytest.mark.parametrize("op,root,a,b,expected", [
    ("sum", read("收入", 21, 35), read("现金", 1, 5), read("在线", 20, 30), [4, 10]),
    ("difference", read("净额", 19, 25), read("总额", 20, 30), read("退款", 1, 5), [10, -4]),
    ("ratio", read("达成率", 120, 50, "%"), read("实际", 120, 100), read("目标", 100, 200), [-15, -55]),
    ("product", read("成交", 0, 30), read("订单", 0, 2, "单"), read("单价", 9, 15, "元/单"), [24, 6]),
    ("product", read("实际", 100, 125), read("基准", 100, 100), read("达成率", 100, 125, "%"), [0, 25]),
])
def test_identities_use_parent_units_and_no_division_by_zero(op, root, a, b, expected):
    result = formula_result(op, root, [a, b])
    assert [row["contribution"] for row in result["contributions"]] == expected
    assert result["contributions"][0]["contribution_unit"] == root.delta_unit


def test_equation_needs_both_endpoints_not_just_matching_delta():
    with pytest.raises(PlanIssue, match="基期"):
        formula_result("sum", read("收入", 110, 95), [read("现金", 50, 40), read("在线", 50, 45)])
    with pytest.raises(PlanIssue, match="目标期"):
        formula_result("sum", read("收入", 100, 95), [read("现金", 50, 40), read("在线", 50, 45)])
    with pytest.raises(PlanIssue, match="分母为零"):
        formula_result("ratio", read("达成率", 30, 100, "%"), [read("实际", 30, 50), read("目标", 0, 50)])


async def test_formula_and_reused_dimension_have_separate_review_instructions(iso_env):
    session, client, _ = iso_env
    total, count, average = await retail(session, client)
    result = await run(session, total, [
        dict(id="sales", kind="formula", label="收入", operation="product", operands=[count, average],
             countercheck="核对撤单是否被重复统计"),
        dict(id="one", kind="dimension", label="区域调价", dimension="region", countercheck="检查同期未调价区域"),
        dict(id="two", kind="dimension", label="活动影响", dimension="region", countercheck="查看未办活动的区域"),
    ])
    assert result["status"] == "passed"
    sales, one, two = result["results"]
    assert "撤单" in sales["details"][-1]
    assert "未调价" in one["details"][-1] and "未调价" not in str(two["details"])
    assert "未办活动" in two["details"][-1] and "未办活动" not in str(one["details"])
