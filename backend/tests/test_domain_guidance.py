"""An explicit selection changes modeling hints, never another workspace's configuration."""
from __future__ import annotations

import pytest

from app.domain_packs.registry import guidance, options, validate_selection
from tests.test_modeling_onboarding import iso_env  # noqa: F401

SUPPORT = {
    "id": "support", "version": 1, "title": "客服",
    "guidance": {
        "dimension_label": "服务台",
        "subgrain_label": "优先级",
        "event_prompt": "响应超时后，需要向谁核实？",
        "event_terms": ["超时"],
        "validation_hints": ["区分工作时间和自然时间。"],
        "investigation_hints": ["复查 SLA 首次响应时间。"],
        "spec_example": "按来电日计算平均响应时间。",
        "revision_example": "调整服务台的营业时间。",
    },
}


@pytest.mark.asyncio
async def test_workspace_pack_changes_calendar_and_investigation_guide_without_cross_talk(iso_env):
    _, client, _ = iso_env
    path = "/api/modeling/workspaces"

    async def create(name):
        result = await client.post(path, json={"name": name})
        assert result.is_success, result.text
        return path + "/" + result.json()["id"]

    async def choose(workspace, pack):
        updated = await client.patch(workspace, json={"business_settings": {"domain_pack": pack}})
        assert updated.is_success, updated.text
        detail = await client.get(workspace)
        assert detail.is_success, detail.text
        return detail.json()["onboarding_state"]["domain_options"]

    support = await create("客服 SLA")
    shipping = await create("发运")
    plain = await choose(support, "auto")
    assert plain["guidance"]["id"] == "generic"
    assert set(plain["calendars"]) == {"standard_daily", "workdays_mon_fri"}
    actual = await choose(support, SUPPORT)
    assert actual["guidance"]["investigation_hints"] == SUPPORT["guidance"]["investigation_hints"]
    assert "超时" in actual["guidance"]["event_terms"]
    assert "服务台" not in str(actual["packs"])
    assert actual["guidance"]["event_prompt"] == SUPPORT["guidance"]["event_prompt"]
    other = await choose(shipping, "logistics")
    assert "服务台" not in str(other)
    assert "承运" in str(other["guidance"]["investigation_hints"])
    assert set(other["calendars"]) == {*plain["calendars"], "logistics_7d"}
    changed = await choose(shipping, "manufacturing")
    assert "承运" not in str(changed["guidance"])
    assert "产能" in str(changed["guidance"]["validation_hints"])
    assert set(changed["calendars"]) == {*plain["calendars"], "factory_2shift", "factory_3shift"}
    restored = await client.get(support)
    assert restored.json()["onboarding_state"]["domain_options"] == actual
    generic = await choose(shipping, "generic")
    assert generic == plain
    assert "工厂" not in str(generic["guidance"])


def test_guidance_uses_fresh_containers_and_never_defines_new_executors():
    display = options("manufacturing")
    display["guidance"]["investigation_hints"].clear()
    display["packs"][0]["calendars"].clear()
    assert guidance("manufacturing")["investigation_hints"]
    assert guidance("generic")["calendars"]
    assert guidance("auto") == guidance("generic")
    assert validate_selection(SUPPORT)["guidance"] == SUPPORT["guidance"]


@pytest.mark.parametrize("unsupported", [
    {"period_rule": "once_per_period"}, {"model": "llm"}, {"sql": "SELECT 1"},
    {"validation_hints": [{"op": "eval"}]}, {"event_prompt": "  "},
    {"investigation_hints": ["x"] * 7}, {"event_terms": ["x"] * 33},
    {"spec_example": 0}, {"calendars": {"every_day": "全天"}},
])
def test_custom_guide_does_not_extend_runtime_capabilities(unsupported):
    with pytest.raises(ValueError):
        validate_selection({**SUPPORT, "guidance": unsupported})


async def test_explicit_customer_service_prompt_and_plain_onboarding(iso_env):
    from tests.test_measure_journeys import api, workspace, fields
    _, client, _ = iso_env
    path = await workspace(client, "服务响应时长")
    guide = await client.get("/api/modeling/samples/blank_input_guide/download/guide_md")
    assert guide.is_success and "指标含义" in guide.text
    assert not any(t in guide.text for t in ("班次", "报废", "产量"))
    await api(client, "PATCH", path, json={"business_settings": {"domain_pack": SUPPORT}})
    await api(client, "POST", path + "/documents", json={"title": "处理说明", "raw_text": "超时需关联负责人确认。"})
    detail = await api(client, "PUT", path + "/field-mappings", json=fields("average", "分钟"))
    ob = detail["onboarding_state"]
    assert ob["business_settings"]["shift_mode"] == "none"
    assert "shift_mode_no_shift_column" not in str(ob)
    assert SUPPORT["guidance"]["event_prompt"] in [q["title"] for q in detail["questions"]]
    assert any("服务台" in c["label"] for c in detail["candidates"])


async def test_customer_rollup_text_does_not_request_factor_or_capacity_rules(iso_env):
    from tests.test_measure_journeys import api, workspace, fields
    _, client, _ = iso_env
    path = await workspace(client, "门店达成率")
    await api(client, "POST", path + "/documents", json={
        "title": "汇总规范", "raw_text": "同一天同一门店有多条记录。按日汇总，活跃会员按天去重。"})
    roles = dict(fields("ratio", "%"), metric_grain="day", denominator_column="weight_qty",
                 denominator_is_capacity_ceiling=False, ratio_policy="unbounded")
    detail = await api(client, "PUT", path + "/field-mappings", json=roles)
    assert not {q["question_key"] for q in detail["questions"]} & {
        "deduction_date_attribution", "multi_row_capacity_dedup", "factor_rollup_closure_scope"}
