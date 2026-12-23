"""Maintain a specific published metric in a workspace containing an earlier candidate."""
import os
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate
from app.db.models_monitoring import MetricWatch
from tests.fakes import auth_env
from tests.test_measure_journeys import api, fields, workspace
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


SCENES = {
    "support": ("客服工单数", "count", "件", [3, 4]),
    "subscriptions": ("月活用户", "distinct_count", "人", [2, 3]),
    "retail": ("门店营收增长率", "growth", "%", [300, -20]),
}


async def published(env, scene="support"):
    db, client, _ = env
    name, kind, unit, totals = SCENES[scene]
    path = await workspace(client, name)
    rows = [{"period": p, "expected_value": v} for p, v in zip(("2026-04", "2026-05"), totals, strict=True)]
    await api(client, "POST", path + "/documents", json={
        "title": "业务月报", "doc_role": "reference_answer", "raw_text": "台账核对",
        "structured_tables": [{"sheet": "月报", "columns": list(rows[0]), "rows": rows}],
    })
    await api(client, "PUT", path + "/field-mappings", json=fields(kind, unit))
    await api(client, "POST", path + "/verify", json={})
    detail = await api(client, "GET", path)
    candidate, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    key = candidate["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key], "request_id": scene,
    })
    metric = (await db.scalars(select(SemanticMetric))).one()
    # An unrelated pending draft sorts first and must never be selected by the link.
    db.add(ModelingCandidate(workspace_id=detail["id"], candidate_key="000_other", kind="metric", label="另一项草稿"))
    await db.commit()
    reopened = await api(client, "GET", path)
    assert [c["candidate_key"] for c in reopened["candidates"] if c["kind"] == "metric"] == ["000_other", key]
    return path, key, dict(metric=metric.key, version=metric.version)


async def test_metric_link_pins_origin_edition_and_current_builder(iso_env):
    db, client, _ = iso_env
    path, key, target = await published(iso_env)
    detail = await api(client, "GET", path, params=target)
    assert detail["target_candidate"] == key
    other = await api(client, "POST", "/api/modeling/workspaces", json={"name": "另一个空间"})
    assert (await client.get("/api/modeling/workspaces/" + other["id"], params=target)).status_code == 409
    assert (await client.get(path, params={"metric": target["metric"]})).status_code == 409
    stale = {**target, "version": target["version"] + 1}
    assert (await client.get(path, params=stale)).status_code == 409
    requests = {
        "/verify": {"candidate_keys": [key]},
        "/impact-preview": {"selected_candidate_keys": [key]},
        "/publish": {"selected_candidate_keys": [key], "request_id": "maintain", "expected_revision": detail["revision"]},
        "/watch-draft": {"candidate_key": key, "explicit_all_scope": True},
        "/reimport-v2": {"candidate_key": key, "title": "修订说明", "raw_text": "事后核对"},
        "/v2-diff/apply": {"candidate_key": key, "accept_fields": [], "reject_fields": []},
    }
    for suffix, body in requests.items():
        r = await client.post(path + suffix, params=stale, json=body)
        assert r.status_code == 409, (suffix, r.text)
        wrong = {k: ["000_other"] if k.endswith("_keys") else "000_other" if k == "candidate_key" else v
                 for k, v in body.items()}
        r = await client.post(path + suffix, params=target, json=wrong)
        assert r.status_code == 409, (suffix, r.text)
    password = uuid4().hex
    admin = await auth_env.turn_on_local("maintainer", uuid4().hex)
    try:
        await auth_env.make_user("reader", "user", password)
        async with aclosing(await auth_env.login("reader", password)) as reader:
            assert (await reader.get(path)).status_code == 200
            assert (await reader.get(path, params=target)).status_code == 403
            for suffix, body in requests.items():
                assert (await reader.post(path + suffix, params=target, json=body)).status_code == 403
    finally:
        await admin.aclose()
        remember_settings({})
    assert not await db.scalar(select(MetricWatch))


async def test_unknown_revision_target_is_never_replaced_by_first_metric(iso_env):
    _, client, _ = iso_env
    path, _, _ = await published(iso_env)
    before = await api(client, "GET", path)
    result = await client.post(path + "/reimport-v2", json={
        "candidate_key": "not_available", "title": "已下线指标", "raw_text": "按日汇总",
    })
    assert result.status_code == 422
    after = await api(client, "GET", path)
    for field in ("documents", "candidates", "revision"):
        assert before[field] == after[field]


async def test_watch_invalid_numbers_do_not_turn_into_defaults(iso_env):
    db, client, _ = iso_env
    path, key, _ = await published(iso_env)
    rule = dict(direction="up", change_unit="abs", threshold_delta=4, recover_abs=1,
                consecutive=2, recover_periods=2)
    for field, value in [("threshold_delta", n) for n in ["", "unknown", None, 0, -1, True]] + [
        ("consecutive", 1.2), ("consecutive", 0), ("recover_periods", 31), ("recover_abs", -3),
        ("change_unit", "pp"), ("direction", ""), ("consecutive", True),
    ]:
        r = await client.post(path + "/watch-draft", json={
            "candidate_key": key, "explicit_all_scope": True, "rule": {**rule, field: value},
        })
        assert r.status_code == 422, (field, value, r.status_code)
    assert not await db.scalar(select(MetricWatch))


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires production UI and Chrome")
@pytest.mark.parametrize("scene", SCENES)
async def test_card_to_model_and_watch_in_browser(iso_env, scene):
    db, _, tmp = iso_env
    _, key, target = await published(iso_env, scene)
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / scene
    out.mkdir(parents=True, exist_ok=True)
    await _run_browser(out, scene, key, script="check-modeling-maintenance.mjs")
    watch = (await db.scalars(select(MetricWatch))).one()
    assert watch.metric_key == target["metric"] and watch.state == "draft"
    rule = watch.draft_config["rule"]
    assert (rule["direction"], rule["change_unit"], rule["consecutive"], rule["recover_periods"]) == {
        "support": ("up", "abs", 1, 3), "subscriptions": ("both", "pct", 1, 3), "retail": ("down", "pp", 1, 3),
    }[scene]
    expected = {
        "support": {"threshold_delta": 4, "recover_abs": .5},
        "subscriptions": {"rise_pct": 8, "drop_pct": 8, "recover_pct": .5},
        "retail": {"drop_pp": 3, "recover_pp": .5},
    }[scene]
    assert expected.items() <= rule.items()
