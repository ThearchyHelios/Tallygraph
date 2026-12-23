"""Start from regular workbook and watch editors. No SQL, manual snapshots or mocked diagnoses."""
import pytest
from sqlalchemy import select

from app.api import deps
from app.db.models_identity import User
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.db.models_plans import PlanRun
from app.monitoring.plan_worker import watch_owner
from app.monitoring.worker import claim_pending_observations, process_claimed_observation
from tests.test_attribution_plans import PATH, prepare
from tests.test_measure_journeys import api
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_plan_engine import retail

WATCHES = "/api/monitoring/watches"
PAIR = {"base_period": "2026-04", "target_period": "2026-05"}


async def watch(client, key, *, direction="down", budget=12, total=None):
    config = {
        "grain": "month", "baseline": {"kind": "previous_period"},
        "rule": {"direction": direction, "change_unit": "abs", "threshold_delta": .5,
                 "consecutive": 1, "recover_periods": 1, "recover_abs": .1},
        "budget": {"max_queries": budget, "max_seconds": 60, "max_llm_calls": 0},
    }
    if total is not None:
        config["budget"]["max_source_requests"] = total
    created = await api(client, "POST", WATCHES, json={
        "name": "每月异常复盘", "metric_key": key, "draft_config": config,
    })
    path = WATCHES + "/" + created["id"]
    await api(client, "POST", path + "/versions", json={"expected_revision": created["revision"]})
    return await api(client, "POST", path + "/state", json={"expected_revision": 2, "state": "shadow", "version": 1})


async def observe(client, wid, inline=True):
    return await api(client, "POST", WATCHES + "/" + wid + "/check",
                     json={"target_period": PAIR["target_period"], "run_diagnosis_inline": inline})


async def test_unbinding_before_the_queued_diagnosis_prevents_execution(iso_env):
    session, client, _ = iso_env
    key, draft = await prepare(client, "营业额", "sum", "元")
    configured = await watch(client, key)
    plan = await pin(client, await release(client, key, draft), configured)
    await observe(client, configured["id"], inline=False)
    await pin(client, plan, configured, version=None)
    [oid] = await claim_pending_observations(session, worker_id="background")
    response = await process_claimed_observation(session, oid)
    assert response["diagnosis_run_id"]
    assert not await session.scalar(select(PlanRun.id).where(PlanRun.watch_id == configured["id"]))


async def release(client, key, draft):
    plan = await api(client, "POST", PATH, json={"metric_key": key, "draft": draft})
    path = PATH + "/" + plan["id"]
    trial = await api(client, "POST", path + "/trial", json={
        "expected_revision": plan["revision"], "pairs": [PAIR],
    })
    assert trial["runs"][0]["status"] == "passed", trial
    return await api(client, "POST", path + "/publish", json={
        "expected_revision": trial["revision"], "reason": "两期复核通过",
    })


async def pin(client, plan, monitored, version=1):
    return await api(client, "POST", PATH + "/" + plan["id"] + "/bind", json={
        "watch_id": monitored["id"], "watch_version": 1, "version": version,
        "expected_revision": plan["revision"],
    })


@pytest.mark.parametrize("label, kind, unit, direction, values, inline", [
    ("门店营业额", "sum", "元", "down", (48, 40), True),
    ("订阅月活", "distinct_count", "人", "up", (2, 3), False),
])
async def test_report_links_to_frozen_plan_run_with_the_default_watch_budget(
        iso_env, label, kind, unit, direction, values, inline):
    session, client, _ = iso_env
    key, draft = await prepare(client, label, kind, unit)
    monitored = await watch(client, key, direction=direction)
    plan = await pin(client, await release(client, key, draft), monitored)
    path = PATH + "/" + plan["id"]
    # An unfinished edit cannot affect the published plan bound to this version.
    edited = await api(client, "PUT", path, json={
        "expected_revision": plan["revision"], "draft": {"title": "未发布的新草稿"},
    })
    response = await observe(client, monitored["id"], inline=inline)
    if not inline:
        assert response["observation"]["diagnosis_status"] == "pending"
        [oid] = await claim_pending_observations(session, worker_id="background")
        response = await process_claimed_observation(session, oid)
    run_id = response["diagnosis_run_id"]
    assert run_id and response["diagnosis_report"]["status"] == "completed"
    lookup = await api(client, "GET", PATH + "/by-report/" + run_id)
    [linked] = lookup["plans"]
    assert linked["id"] == plan["id"] and linked["version"] == 1 and linked["title"] == draft["title"]
    assert linked["status"] == "passed", linked
    detail = await api(client, "GET", path)
    assert detail["revision"] == edited["revision"] and detail["draft"]["title"] == "未发布的新草稿"
    run, = [row for row in detail["runs"] if row["watch_id"]]
    assert run["id"] == linked["run_id"] and run["diagnosis_run_id"] == run_id
    assert (run["watch_id"], run["watch_version"], run["version"]) == (monitored["id"], 1, 1)
    assert run["status"] == "passed" and run["draft"]["title"] == draft["title"]
    pair, = run["pairs"]
    assert (pair["base_value"], pair["target_value"]) == values
    assert pair["results"][0]["closure_verified"] is (kind == "sum")
    meter = response["diagnosis_report"]["investigation"]
    assert pair["watch_queries"] == 2 and pair["watch_queries"] + meter["queries_used"] <= 12
    assert pair["watch_source_requests"] > pair["watch_queries"]
    assert pair["watch_total_source_requests"] == pair["watch_source_requests"] + meter["total_source_requests"]
    # A duplicate report is not another plan execution.
    await observe(client, monitored["id"])
    again = await api(client, "GET", path)
    assert [item["id"] for item in again["runs"] if item["watch_id"]] == [run["id"]]


async def test_budget_refusal_is_visible_without_losing_the_original_report(iso_env):
    _, client, _ = iso_env
    key, draft = await prepare(client, "门店营业额", "sum", "元")
    monitored = await watch(client, key, total=17)
    plan = await pin(client, await release(client, key, draft), monitored)
    response = await observe(client, monitored["id"])
    assert response["diagnosis_report"]["status"] == "completed"
    lookup = await api(client, "GET", PATH + "/by-report/" + response["diagnosis_run_id"])
    [linked] = lookup["plans"]
    assert linked["status"] == "blocked"
    detail = await api(client, "GET", PATH + "/" + plan["id"])
    pair = detail["runs"][0]["pairs"][0]
    assert pair["status"] == "blocked" and "预算" in pair["issues"][0]
    assert pair["watch_total_source_requests"] == 17
    assert not pair["results"]


async def test_changed_evidence_version_blocks_only_the_affected_plan(iso_env):
    session, client, _ = iso_env
    key, orders, _ = await retail(session, client)
    monitored = await watch(client, key)
    draft = {"title": "核对订单", "nodes": [
        dict(id="orders", kind="hypothesis", label="订单下降", evidence_key=orders, evidence_direction="drop")
    ]}
    linked = await pin(client, await release(client, key, draft), monitored)
    standalone = {"title": "仅按区看", "nodes": [
        dict(id="region", kind="dimension", label="按区看营业额", dimension="region")
    ]}
    other = await pin(client, await release(client, key, standalone), monitored)
    changed = await session.scalar(select(SemanticMetric).where(SemanticMetric.key == orders))
    changed.version += 1
    await session.commit()
    response = await observe(client, monitored["id"])
    lookup = await api(client, "GET", PATH + "/by-report/" + response["diagnosis_run_id"])
    assert {p["id"]: p["status"] for p in lookup["plans"]} == {linked["id"]: "blocked", other["id"]: "passed"}
    stale = await api(client, "GET", PATH + "/" + linked["id"])
    pair = stale["runs"][0]["pairs"][0]
    assert "重新试运行" in pair["issues"][0]
    assert pair["watch_source_requests"] == 0 and not pair["results"] and "evidence" not in pair


async def test_watch_identity_tracks_the_pinned_account_and_rechecks_revocation(iso_env, monkeypatch):
    session, client, _ = iso_env
    key, _ = await prepare(client)
    configured = await watch(client, key, direction="up")
    record = await session.get(MetricWatch, configured["id"])
    version = await session.scalar(select(MetricWatchVersion).where(MetricWatchVersion.watch_id == record.id))
    person = User(username=version.execution_principal_ref, role="builder")
    session.add(person)
    await session.commit()
    assert await watch_owner(session, record) == "local"
    monkeypatch.setattr(deps, "auth_mode", lambda: "local")
    assert await watch_owner(session, record) == "local:" + person.id
    outsider = deps.Principal(username="other", user_id="other", mode="local", role="builder", verified=True)
    assert await watch_owner(session, record, principal=outsider) is None
    person.disabled = True
    await session.commit()
    assert await watch_owner(session, record) is None
