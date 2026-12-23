"""Use a selected business definition only when the plan, catalog and account agree."""
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from app.api import deps
from app.api.plan_assistance import Interview, context
from app.chat.definitions import directory
from app.db.models_metrics import SemanticMetric
from app.db.models_plans import AttributionPlan
from tests.test_attribution_plans import PATH, api, prepare
from tests.test_measure_journeys import fields
from tests.test_modeling_business_names import publish_ratio
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser

SCENES = [
    ("retail", "零售销售额", "sum", "元"),
    ("subscription", "订阅月活", "distinct_count", "人"),
    ("support", "客服评分", "weighted_average", "分"),
]


async def _metric(env, title, kind, unit):
    db, client, _ = env
    key, draft = await prepare(client, title, kind, unit)
    entry, = [e for e in await directory(db, []) if e.metric and e.metric.key == key]
    selected = await api(client, "GET", "/api/monitoring/metrics/definition", params={"ref": entry.ref})
    assert selected["metric_key"] == key
    return key, entry.ref, draft


async def _unrelated_definition(env, key):
    db, client, _ = env
    selected = next(m for m in (await api(client, "GET", PATH + "/catalog"))["metrics"] if m["key"] == key)
    ws = await api(client, "POST", "/api/modeling/workspaces", json={
        "name": "A 分组样本量", "source_ids": [selected["source_id"]], "description": "按月统计记录行数。",
        "save_description_as_spec": True,
    })
    path = "/api/modeling/workspaces/" + ws["id"]
    mapped = await api(client, "PUT", path + "/field-mappings", json=fields("count", "行"))
    metric, = [m for m in mapped["candidates"] if m["kind"] == "metric"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": mapped["revision"], "selected_candidate_keys": [metric["candidate_key"]],
        "request_id": "other",
    })
    other, = [e for e in await directory(db, []) if e.metric and e.metric.key != key]
    return other.metric.key, other.ref


async def test_plan_selection_is_checked_before_edit_assist_and_create(iso_env, monkeypatch):
    db, client, _ = iso_env
    key, ref, draft = await _metric(iso_env, "订阅月活", "distinct_count", "人")
    unrelated, other_ref = await _unrelated_definition(iso_env, key)
    body = {"metric_key": key, "draft": draft, "definition_ref": ref}
    assert (await client.post(PATH, json={**body, "metric_key": unrelated})).status_code == 409
    first = await api(client, "POST", PATH, json=body)
    path = PATH + "/" + first["id"]
    edits = {"draft": {**first["draft"], "title": "用户留存核查"}, "expected_revision": 1, "definition_ref": ref}
    with monkeypatch.context() as patch:
        patch.setattr(deps, "current_principal", lambda: deps.Principal(username="other", mode="local", role="builder"))
        assert (await client.put(path, json=edits)).status_code == 404
    assert (await client.put(path, json={**edits, "definition_ref": other_ref})).status_code == 409
    updated = await api(client, "PUT", path, json=edits)
    assert updated["draft"] == edits["draft"]
    metric = await db.scalar(select(SemanticMetric).where(SemanticMetric.key == key))
    metric.version += 1
    await db.commit()
    assert not any(item.ref == ref for item in await directory(db, []))
    catalog = await api(client, "GET", PATH + "/catalog")
    assert next(m for m in catalog["metrics"] if m["key"] == key)["edition"] == metric.version
    assert (await client.post(PATH, json=body)).status_code == 409
    assert (await client.put(path, json={**edits, "expected_revision": 2})).status_code == 409
    assert (await client.post(PATH + "/assist", json={**body, "message": "检查月活变化", "mode": "create"})).status_code == 409
    remaining, = (await api(client, "GET", PATH))["plans"]
    assert remaining["id"] == first["id"] and remaining["revision"] == 2


async def _legacy_ratio(env):
    db, _, _ = env
    metric = await publish_ratio(env, "门店销售达成率", "sales_log")
    metric.name = "sales_log 核心指标"
    await db.commit()
    entry, = [e for e in await directory(db, []) if e.metric and e.metric.key == metric.key]
    assert entry.name == "门店销售达成率"
    return metric, entry.ref


async def test_catalog_and_plan_names_match_the_published_definition(iso_env, monkeypatch):
    db, client, _ = iso_env
    metric, ref = await _legacy_ratio(iso_env)
    with monkeypatch.context() as patch:
        patch.setattr(deps, "current_principal", lambda: deps.Principal(username="reader", mode="local", role="user"))
        assert (await client.get(PATH + "/catalog")).status_code == 403
    selected = await api(client, "GET", "/api/monitoring/metrics/definition", params={"ref": ref})
    catalog = await api(client, "GET", PATH + "/catalog")
    option, = catalog["metrics"]
    assert option["name"] == selected["name"] and option["edition"] == metric.version
    body = {"metric_key": metric.key, "definition_ref": ref, "draft": {"title": "按门店比较达成率"}}
    prompt = Interview(**body, mode="create", message="仅按门店比较达成率。")
    _, _, _, root, choices, _ = await context(db, prompt)
    assert root == option and choices == [option]
    plan = await api(client, "POST", PATH, json=body)
    listed, = (await api(client, "GET", PATH))["plans"]
    detail = await api(client, "GET", PATH + "/" + plan["id"])
    assert plan["metric_name"] == listed["metric_name"] == detail["metric_name"] == selected["name"]
    await db.refresh(metric)
    assert metric.name == "sales_log 核心指标"


async def open_plan_in_browser(env, scene, title, kind, unit):
    db, client, tmp = env
    key, ref, draft = await _metric(env, title, kind, unit)
    other_key, other_ref = await _unrelated_definition(env, key)
    legacy, legacy_ref = await _legacy_ratio(env)
    created = []
    for suffix in ("按地区", "按业务渠道"):
        body = {"metric_key": key, "draft": {**draft, "title": title + suffix}}
        created.append(await api(client, "POST", PATH, json=body))
    # The most recently updated plan is not the first one the user will choose.
    private = await api(client, "POST", PATH, json={"metric_key": key, "draft": {**draft, "title": "其他人的方案"}})
    outsider = await db.get(AttributionPlan, private["id"])
    outsider.owner = "local:someone_else"
    await db.commit()
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "plans" / scene
    out.mkdir(parents=True, exist_ok=True)
    data = {"key": key, "ref": ref, "otherKey": other_key, "otherRef": other_ref,
            "legacyKey": legacy.key, "legacyRef": legacy_ref,
            "plans": [p["id"] for p in created], "outsider": outsider.id}
    await _run_browser(out, scene, json.dumps(data), script="check-plan-definition.mjs")
    current = (await api(client, "GET", PATH))["plans"]
    assert len(current) == 3 and all(not p["active_version"] for p in current)
    assert all(not p["runs"] for p in current)
    assert all(p["draft"] == next(item["draft"] for item in current if p["id"] == item["id"]) for p in created)


@pytest.mark.skipif(not os.environ.get("AGENTLAB_MODELING_DIST"), reason="requires production UI and Chrome")
@pytest.mark.parametrize("scene,title,kind,unit", SCENES)
async def test_plan_entry_choice_in_browser(iso_env, scene, title, kind, unit):
    await open_plan_in_browser(iso_env, scene, title, kind, unit)
