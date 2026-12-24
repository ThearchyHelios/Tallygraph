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


@pytest.mark.parametrize("scene", CASES, ids=lambda scene: scene[0])
async def test_budget_cannot_enable_ai_in_rule_only_watches(iso_env, scene):
    _, client, _ = iso_env
    targets = await prepare(iso_env, scene)
    paths = [ROOT + "watches/" + t["id"] for t in targets]
    protected = {
        "retail": {"budget": {"max_llm_calls": 0, "investigation_mode": "autonomous"}},
        "support": {"budget": {"max_llm_calls": 1, "investigation_mode": "deterministic"}},
        "subscriptions": {"budget": {"max_llm_calls": 0}},
    }[scene[0]]
    changed = await client.patch(paths[0], json={"expected_revision": targets[0]["revision"], "draft_config": protected})
    assert changed.is_success, changed.text
    targets[0]["revision"] = changed.json()["revision"]
    original = [(await client.get(path)).json()["draft_config"] for path in paths]
    batch = MAINT + "drafts"
    settings = dict(max_llm_calls=4, max_seconds=65)
    assert (await client.post(MAINT + "defaults", json=dict(revision=0, settings=settings))).is_success
    for payload in (dict(targets=targets, settings=settings), dict(targets=targets, defaults_revision=1)):
        result = await client.post(batch, json=payload)
        assert result.status_code == 200, result.text
        rows = {i["id"]: i for i in result.json()["items"]}
        first, other = [rows[t["id"]] for t in targets]
        assert first["after"]["max_llm_calls"] == original[0]["budget"]["max_llm_calls"]
        assert first["kept_model_budget"] and not other["kept_model_budget"]
        assert other["after"]["max_llm_calls"] == 4
        assert all(i["after"]["max_seconds"] == 65 for i in rows.values())
    saved = await client.post(batch, json=dict(payload, confirm=result.json()["confirm"]))
    assert saved.json()["saved"] == 2
    current = [(await client.get(path)).json()["draft_config"] for path in paths]
    assert current[0]["budget"] == {**original[0]["budget"], "max_seconds": 65}
    assert current[1]["budget"]["max_llm_calls"] == 4
    receipt = (await client.get(MAINT + "overview")).json()["receipts"][0]
    undo = dict(undo=receipt["id"])
    undo["confirm"] = (await client.post(batch, json=undo)).json()["confirm"]
    assert (await client.post(batch, json=undo)).json()["saved"] == 2
    assert [(await client.get(path)).json()["draft_config"] for path in paths] == original


async def test_confirmed_undo_only_restores_its_own_previous_model_budget_and_optional_schedule(iso_env):
    _, client, _ = iso_env
    await setup_metrics(iso_env, CASES[0])
    watch = (await client.post(ROOT + "watches", json={"name": "轮值", "metric_key": "eligible_total",
        "draft_config": {"explicit_all_scope": True, "budget": {"max_llm_calls": 2}}})).json()
    path = ROOT + "watches/" + watch["id"]
    original = (await client.get(path)).json()["draft_config"]
    assert "schedule" not in original
    target = {"id": watch["id"], "revision": watch["revision"]}
    payload = {"targets": [target], "settings": {"max_llm_calls": 0, "cron": "0 8 * * *"}}
    batch = MAINT + "drafts"
    preview = (await client.post(batch, json=payload)).json()
    assert (await client.post(batch, json=dict(payload, confirm=preview["confirm"]))).json()["saved"] == 1
    target["revision"] += 1
    blocked = (await client.post(batch, json={"targets": [target], "settings": {"max_llm_calls": 2}})).json()
    assert blocked["items"][0]["kept_model_budget"] and not blocked["items"][0]["changed"]
    receipt = (await client.get(MAINT + "overview")).json()["receipts"][0]
    undo = {"undo": receipt["id"]}
    preview = (await client.post(batch, json=undo)).json()
    assert preview["items"][0]["after"]["max_llm_calls"] == 2
    assert (await client.get(path)).json()["draft_config"]["budget"]["max_llm_calls"] == 0
    assert (await client.post(batch, json=dict(undo, confirm=preview["confirm"]))).json()["saved"] == 1
    assert (await client.get(path)).json()["draft_config"] == original


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("scene", CASES, ids=lambda x: x[0])
async def test_watch_maintenance_browser(iso_env, scene, monkeypatch):
    _, client, tmp = iso_env
    targets = await prepare(iso_env, scene)
    first = targets[0]
    disabled = await client.patch(ROOT + "watches/" + first["id"], json={
        "expected_revision": first["revision"], "draft_config": {"budget": {"max_llm_calls": 0}},
    })
    assert disabled.is_success
    first["revision"] = disabled.json()["revision"]
    await _other_watches(iso_env[0])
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


async def _other_watches(session):
    from app.db.base import utcnow
    from app.db.models_monitoring import MetricWatch

    from datetime import timedelta
    now = utcnow() - timedelta(days=1)
    # Equal timestamps, one hidden match and the only visible fault at the end.
    session.add_all(MetricWatch(
        id=f"watch{index:03}", created_at=now, owner="Group_10%" if index == 1 else "GroupA100",
        name="复核对象" + str(index), metric_key="eligible_total",
        last_error="internal failure" if index <= 1 else None,
        draft_config={"_source_access": {"connection": "revoked"}} if not index else {},
    ) for index in range(54))
    await session.commit()


@pytest.mark.parametrize("scene", CASES, ids=lambda x: x[0])
async def test_find_authorized_fault_beyond_first_pages(iso_env, scene):
    session, client, _ = iso_env
    await setup_metrics(iso_env, scene)
    await _other_watches(session)

    async def search(**params):
        result = await client.get(MAINT + "overview", params=params)
        assert result.is_success and "internal failure" not in result.text
        return result.json()

    result = await search(issues=True)
    assert [item["id"] for item in result["items"]] == ["watch001"]
    assert result["next_cursor"] is None
    assert (await search(q=" group_10% "))["items"] == result["items"]
    assert not (await search(q="复核对象0"))["items"]
    assert not (await search(issues=True, q="GroupA"))["items"]
    items, cursor = [], ""
    while True:
        page = await search(q="复核", limit=17, cursor=cursor)
        items += [item["id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
        assert cursor == items[-1] and len(items) <= 53
    assert items == [f"watch{index:03}" for index in range(53, 0, -1)]
