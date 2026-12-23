"""Exercise admin defaults, partial edits, concurrency and audit-based recovery."""
from contextlib import aclosing
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.auth import remember_settings
from tests.fakes import auth_env
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser

ROOT = "/api/monitoring/"
MAINT = ROOT + "maintenance/"


async def prepare(env, scene):
    _, client, _ = env
    _, name, other = await setup_metrics(env, scene)
    targets = []
    for key, title in (("eligible_total", name), ("other_total", other)):
        result = await client.post(ROOT + "watches", json={
            "name": title + "提醒", "metric_key": key,
            "draft_config": {"explicit_all_scope": True, "schedule": {"cron": "0 8 * * *", "on_data_update": True},
                             "budget": {"max_queries": 6, "max_seconds": 45, "max_llm_calls": 1},
                             "baseline": {"kind": "same_weekday_median", "lookback_weeks": 6, "min_points": 4}},
        })
        assert result.status_code == 201, result.text
        targets.append({k: result.json()[k] for k in ("id", "revision")})
    return targets


@pytest.mark.parametrize("scene", CASES, ids=lambda x: x[0])
async def test_change_is_atomic_scoped_and_reversible(iso_env, scene):
    _, client, _ = iso_env
    targets = await prepare(iso_env, scene)
    first, second = [ROOT + "watches/" + t["id"] for t in targets]
    initial = (await client.get(first)).json()
    defaults = dict(settings=dict(cron="0 9 * * *", max_seconds=50), revision=0)
    for bad in (dict(max_llm_calls=-1), dict(cron="bad"), dict(timezone="Bad"), dict(max_seconds=400),
                dict(max_queries=True), dict(rule={}), dict(max_seconds=0)):
        assert (await client.post(MAINT + "defaults", json=dict(settings=bad, revision=0))).status_code == 422
    assert (await client.post(MAINT + "defaults", json=defaults)).status_code == 200
    assert (await client.post(MAINT + "defaults", json=defaults)).status_code == 409
    assert (await client.get(first)).json() == initial
    assert "watch_preferences" not in (await client.get("/api/settings")).text
    page = (await client.get(MAINT + "overview?limit=1")).json()
    last = (await client.get(MAINT + "overview?cursor=" + page["next_cursor"])).json()
    assert {i["id"] for i in page["items"] + last["items"]} == {t["id"] for t in targets}
    payload = dict(targets=targets, defaults_revision=1, settings=dict(max_seconds=60))

    async def preview(body):
        res = await client.post(MAINT + "drafts", json=body)
        assert res.status_code == 200, res.text
        return dict(body, confirm=res.json()["confirm"])

    proceed = await preview(payload)
    assert (await client.get(first)).json() == initial
    assert (await client.post(MAINT + "drafts", json={**proceed, "settings": {"max_seconds": 59}})).status_code == 409
    assert (await client.patch(second, json=dict(name="人工改名", expected_revision=targets[1]["revision"]))).is_success
    assert (await client.post(MAINT + "drafts", json=proceed)).status_code == 409
    assert (await client.get(first)).json() == initial
    targets[1]["revision"] += 1
    result = await client.post(MAINT + "drafts", json=await preview(payload))
    assert result.json()["saved"] == 2
    current = (await client.get(first)).json()
    assert current["revision"] == initial["revision"] + 1
    assert not current["active_version"] and not current["latest_version"]
    config = current["draft_config"]
    assert config["schedule"] == {"cron": "0 9 * * *", "on_data_update": True}
    assert config["budget"] == {"max_seconds": 60, "max_queries": 6, "max_llm_calls": 1}
    assert config["baseline"] == initial["draft_config"]["baseline"]
    receipt = (await client.get(MAINT + "overview")).json()["receipts"][0]
    undo = await preview(dict(undo=receipt["id"]))
    assert (await client.post(MAINT + "drafts", json=undo)).json()["saved"] == 2
    assert (await client.get(first)).json()["draft_config"] == initial["draft_config"]
    assert not (await client.get(MAINT + "overview")).json()["receipts"][0]["available"]
    assert (await client.get(second)).json()["name"] == "人工改名"
    assert (await client.post(MAINT + "drafts", json=undo)).status_code == 409


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda x: x[0])
async def test_watch_maintenance_browser(iso_env, scene, monkeypatch):
    _, _, tmp = iso_env
    targets = await prepare(iso_env, scene)
    password = uuid4().hex
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "maintenance" / scene[0]
    out.mkdir(parents=True, exist_ok=True)
    admin = await auth_env.turn_on_local(admin="editor", password=password)
    try:
        for username, role in (("reader", "user"), ("maintainer", "builder")):
            await auth_env.make_user(username, role, password=password)
            async with aclosing(await auth_env.login(username, password=password)) as user:
                assert (await user.get(MAINT + "defaults")).status_code == 200
                assert (await user.get(MAINT + "overview")).status_code == (403 if role == "user" else 200)
                assert (await user.post(MAINT + "defaults", json=dict(revision=0, settings={}))).status_code == 403
                if role == "user":
                    assert (await user.post(MAINT + "drafts", json=dict(targets=targets))).status_code == 403
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        await _run_browser(out, scene[0], scene[1], script="check-watch-batch.mjs")
    finally:
        await admin.aclose()
        remember_settings({})
