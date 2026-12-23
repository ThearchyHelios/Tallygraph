"""A published definition and a reused independent card must survive unreviewed edits."""
import pytest

from tests.test_attribution_plans import PATH, prepare
from tests.test_measure_journeys import api, fields
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_worker import watch

CARDS = "/api/semantic-metrics"


async def card(client, key):
    return (await api(client, "GET", CARDS + "/" + key))["metric"]


@pytest.mark.parametrize("title,kind,unit,expected", [
    ("门店收入", "sum", "元", [48, 40]),
    ("订阅月活", "distinct_count", "人", [2, 3]),
    ("客服评分", "weighted_average", "分", [236 / 12, 424 / 50]),
])
async def test_workspace_is_the_only_editor_of_published_definitions(iso_env, title, kind, unit, expected):
    _, client, _ = iso_env
    key, draft = await prepare(client, title, kind, unit)
    original = await card(client, key)
    path = CARDS + "/" + original["id"]
    for patch in ({"unit": "千" + unit}, {"status": "disabled"}, {"key": "renamed"}):
        response = await client.put(path, json={**patch, "expected_version": original["version"]})
        assert response.status_code == 409, response.text
        assert "建模" in response.text
    assert (await client.delete(path)).status_code == 409
    assert (await card(client, key)) == original
    assert original["change_impact"]["workspace_id"]
    await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    report = await api(client, "POST", "/api/monitoring/checks?background=false", json={
        "metric_key": key, "mode": "diagnose", "scope": {},
        "base_period": "2026-04", "target_period": "2026-05", "investigation_mode": "deterministic",
    })
    assert report["status"] == "completed"
    assert report["check_sheet"]["unit"] == unit
    assert [report["base_value"], report["target_value"]] == pytest.approx(expected, abs=0.005)


async def test_reused_independent_card_requires_current_trial_and_impact_confirmation(iso_env):
    _, client, _ = iso_env
    key, _ = await prepare(client, "零售收入", "sum", "元")
    source = (await card(client, key))["source_id"]
    standalone = (await api(client, "POST", CARDS, json={
        "key": "counter", "name": "柜台收入", "source_id": source, "table_name": "rows_table",
        "date_column": "biz_date", "default_time_grain": "month", "sql_expression": "SUM(amount)", "unit": "元",
    }))["metric"]
    path = CARDS + "/" + standalone["id"]
    await api(client, "PUT", path, json={"name": "柜台收入合计", "expected_version": 1})
    await watch(client, standalone["key"])
    change = {"filter_sql": "region = 'A'", "expected_version": 2}
    for patch in (change, {"status": "disabled"}, {"key": "renamed"}):
        response = await client.put(path, json=patch)
        assert response.status_code == 409, response.text
    assert (await client.delete(path)).status_code == 409
    trial = {"date_from": "2026-04-01", "date_to": "2026-04-30", "expected_value": "24"}
    check = path + "/change-preview"
    wrong = await client.post(check, json={"definition": change, **trial, "expected_value": "48"})
    assert wrong.status_code == 422 and "不一致" in wrong.text
    review = await api(client, "POST", check, json={"definition": change, **trial})
    assert (review["previous_value"], review["new_value"]) == (48, 24)
    assert review["change_impact"]["watches"] == 1
    save = {**change, "confirmation": {**trial, "review_id": review["review_id"]}}
    assert (await client.put(path, json={**save, "unit": "万元"})).status_code == 409
    await api(client, "POST", PATH, json={"metric_key": standalone["key"], "draft": {"title": "柜台收入分析"}})
    assert (await client.put(path, json=save)).status_code == 409
    assert (await card(client, standalone["key"]))["version"] == 2
    review = await api(client, "POST", check, json={"definition": change, **trial})
    assert review["change_impact"]["plans"] == 1
    save["confirmation"]["review_id"] = review["review_id"]
    updated = (await api(client, "PUT", path, json=save))["metric"]
    assert updated["version"] == 3
    assert (await client.put(path, json=save)).status_code == 409
    report = await api(client, "POST", CARDS + "/preview", json={
        "metric_id": standalone["id"], "date_from": "2026-05-01", "date_to": "2026-05-31",
    })
    assert report["rows"] == [[24]]


async def test_rollback_cannot_retire_a_metric_referenced_after_publish(iso_env):
    _, client, _ = iso_env
    key, draft = await prepare(client)
    definition = await card(client, key)
    base = "/api/modeling/workspaces/" + definition["change_impact"]["workspace_id"]
    detail = await api(client, "GET", base)
    await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    rejection = await client.post(base + "/rollback", json={
        "expected_revision": detail["revision"], "target_snapshot_version": 1,
        "request_id": "retire-used-definition",
    })
    assert rejection.status_code == 409 and "引用" in rejection.text, rejection.text
    assert (await card(client, key))["status"] == "enabled"
    assert (await api(client, "GET", base))["revision"] == detail["revision"]


@pytest.mark.parametrize("title,kind,unit,corrected", [
    ("门店收入", "sum", "元", "人民币元"),
    ("订阅月活", "distinct_count", "人", "活跃用户"),
    ("客服评分", "weighted_average", "分", "评分点"),
])
async def test_republish_preserves_plan_definition_and_exposes_impact(iso_env, title, kind, unit, corrected):
    _, client, _ = iso_env
    key, draft = await prepare(client, title, kind, unit)
    definition = await card(client, key)
    base = "/api/modeling/workspaces/" + definition["change_impact"]["workspace_id"]
    await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    mapping = fields(kind, corrected)
    detail = await api(client, "PUT", base + "/field-mappings", json=mapping)
    selected = {"selected_candidate_keys": [key]}
    impact = await api(client, "POST", base + "/impact-preview", json=selected)
    assert any("1 个归因方案" in text for text in impact["affected_surfaces"]), impact["affected_surfaces"]
    release = await api(client, "POST", base + "/publish", json={
        **selected, "expected_revision": detail["revision"], "request_id": "change-measure",
    })
    upgraded = release["applied_summary"]["published_metric_map"][key]
    assert upgraded != key
    assert (await card(client, upgraded))["unit"] == corrected
    assert (await card(client, key))["version"] == definition["version"]
    assert (await card(client, key))["unit"] == unit
