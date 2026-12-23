"""Start with a business workbook, not a hand-written query or a database fixture."""
import pytest

from tests.test_measure_journeys import api, fields, workspace
from tests.test_modeling_onboarding import iso_env  # noqa: F401

PATH = "/api/monitoring/plans"


async def prepare(client, title="订阅月活", kind="distinct_count", unit="人"):
    path = await workspace(client, title)
    info = await api(client, "PUT", path + "/field-mappings", json=fields(kind, unit))
    metric, = [c for c in info["candidates"] if c["kind"] == "metric"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [key], "request_id": "analysis",
    })
    catalog = await api(client, "GET", PATH + "/catalog")
    selected = next(m for m in catalog["metrics"] if m["key"] == key)
    assert selected["unit"] == unit and selected["grain"] == "month"
    assert "sql" not in str(selected).lower()
    return key, {"title": title + "按区域排查", "objective": "每月复核变化最大的区域", "nodes": [
        {"kind": "dimension", "id": "region", "label": "按区域核对", "dimension": "region"},
        {"kind": "hypothesis", "id": "holidays", "parent_id": "region", "label": "检查节假日影响"},
    ]}


@pytest.mark.parametrize("title,kind,unit", [("门店收入", "sum", "元"), ("订阅月活", "distinct_count", "人"),
                                           ("客服评分", "weighted_average", "分")])
async def test_separate_business_plans_and_concurrent_edits(iso_env, title, kind, unit):
    _, client, _ = iso_env
    key, draft = await prepare(client, title, kind, unit)
    first, second = [await api(client, "POST", PATH, json={"metric_key": key, "draft": doc})
                     for doc in (draft, {"title": title + "活动复盘"})]
    assert first["id"] != second["id"] and not first["active_version"]
    path = PATH + "/" + first["id"]
    update = {"expected_revision": 1, "draft": {**draft, "objective": "主管每周核对一次"}}
    latest = await api(client, "PUT", path, json=update)
    assert latest["revision"] == 2 and latest["draft"]["nodes"][1]["parent_id"] == "region"
    assert (await client.put(path, json={**update, "draft": draft})).status_code == 409
    assert (await api(client, "GET", path))["draft"]["objective"] == "主管每周核对一次"
    assert (await api(client, "GET", PATH + "/" + second["id"]))["draft"]["nodes"] == []
    assert len((await api(client, "GET", PATH))["plans"]) == 2
    for extra in ({"parent_id": "holidays"}, {"parent_id": "missing"}, {"sql": "not executable"}):
        nodes = [{**draft["nodes"][0], **extra}, draft["nodes"][1]]
        bad = {"expected_revision": 2, "draft": {**draft, "nodes": nodes}}
        assert (await client.put(path, json=bad)).status_code == 422


async def test_ownership_and_changes_to_data_policy_hide_history(iso_env, monkeypatch):
    from app.api import deps
    from app.db.models import DataSource

    session, client, _ = iso_env
    key, draft = await prepare(client)
    plan = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    path = PATH + "/" + plan["id"]
    with monkeypatch.context() as mp:
        mp.setattr(deps, "current_principal", lambda: deps.Principal(username="other", mode="local", role="builder"))
        assert (await client.get(path)).status_code == 404
        assert not (await api(client, "GET", PATH))["plans"]
    metric = next(m for m in (await api(client, "GET", PATH + "/catalog"))["metrics"] if m["key"] == key)
    source = await session.get(DataSource, metric["source_id"])
    source.options = {**source.options, "mask_columns": ["visitor"]}
    await session.commit()
    assert (await client.get(path)).status_code == 404
