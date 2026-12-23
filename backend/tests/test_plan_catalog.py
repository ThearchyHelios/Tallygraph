"""Separate published business measures from a shared workbook."""
import pytest

from tests.test_attribution_plans import PATH, api, prepare
from tests.test_measure_journeys import fields
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("title,second,unit", [("销售收入", "渠道补贴", "元"), ("已处理工单", "新增工单", "件")])
async def test_two_measures_of_same_kind_have_stable_business_identities(iso_env, title, second, unit):
    _, client, _ = iso_env
    key, _ = await prepare(client, title, "sum", unit)
    first, = (await api(client, "GET", PATH + "/catalog"))["metrics"]
    ws = await api(client, "POST", "/api/modeling/workspaces", json={"name": second})
    path = "/api/modeling/workspaces/" + ws["id"]
    await api(client, "PATCH", path, json={"source_ids": [first["source_id"]],
                                          "business_settings": {"domain_pack": "generic"}})
    await api(client, "POST", path + "/documents", json={"title": second, "raw_text": second + "按业务日统计。"})
    info = await api(client, "PUT", path + "/field-mappings", json={
        **fields("sum", unit), "numerator_column": "weight_qty",
    })
    other, = [c for c in info["candidates"] if c["kind"] == "metric"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [other["candidate_key"]],
        "request_id": "secondary",
    })
    both = (await api(client, "GET", PATH + "/catalog"))["metrics"]
    # Published identities are unique even when each workspace has the same local key.
    assert len(both) == 2 and len({m["key"] for m in both}) == 2
    for metric in both:
        answer = await api(client, "POST", "/api/monitoring/checks?background=false", json={
            "metric_key": metric["key"], "mode": "check", "scope": {},
            "base_period": "2026-04", "target_period": "2026-05", "investigation_mode": "deterministic",
        })
        assert [answer["base_value"], answer["target_value"]] == (
            [48, 40] if metric["key"] == key else [12, 50])
    assert {m["name"] for m in both} == {first["name"], other["label"]}
    again = await api(client, "POST", path + "/analyze")
    keys = [c["candidate_key"] for c in again["candidates"] if c["kind"] == "metric"]
    assert keys == [other["candidate_key"]]
