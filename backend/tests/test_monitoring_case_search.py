"""Exercise two distinct business periods, real roles and authorized report projections."""
from __future__ import annotations

from contextlib import aclosing
from datetime import datetime
import sqlite3

import pytest

from app.api.deps import Principal
from app.db.base import SessionLocal, utcnow
from tests.fakes import auth_env
from tests.test_monitoring_cases import ROUTE, get_cases, review_body, reviewed_source, submit, watch_case  # noqa: F401
from tests.test_observation_revisions import B, C, MFG_RECONCILE_SPEC


def add_period(case):
    """Another anomaly in raw synthetic inputs. Do not write diagnoses, reviews or expected scores."""
    with sqlite3.connect(case.path) as db:
        db.execute("""INSERT INTO mfg_shift_prod SELECT 'c'||row_id,?,factory_code,line_code,shift_code,
          replace(shift_start_ts,?,?),date(substr(shift_end_ts,1,10),'+1 day')||substr(shift_end_ts,11),
          gross_qty,planned_qty,theory_qty
          FROM mfg_shift_prod WHERE prod_date=?""", (C, B, C, B))
        db.execute("""INSERT INTO mfg_scrap_log SELECT 'c'||scrap_id,?,?,factory_code,line_code,shift_code,
          scrap_qty FROM mfg_scrap_log WHERE prod_date=?""", (C, C, B))


async def later_run(client, source, factory="F01"):
    r = await client.post(ROUTE + "/checks?background=false", json={
        "metric_key": source["metric_key"], "scope": {"factory_code": factory, "line_code": "L01"},
        "base_period": "2026-11-23", "target_period": C, "mode": "diagnose", "force_drill": True,
        "reconcile_spec": MFG_RECONCILE_SPEC, "investigation_mode": "deterministic",
    })
    assert r.is_success and r.json()["evidence_status"] == "verified", r.text[:160]
    return r.json()["diagnosis_run_id"]


async def act(client, item, action, *, reason="已复查适用范围、反例和依据", key=None, **kwargs):
    return await submit(client, f"/cases/{item['case_id']}/actions", {
        "action": action, "expected_revision": item["revision"], "decision": reason, **kwargs,
    }, key or f"{action}-{item['case_id']}-{item['revision']}")


async def recall(client, run):
    return await client.get(ROUTE + f"/cases/recommendations/{run}")


@pytest.fixture
async def draft_case(reviewed_source, monkeypatch):
    monkeypatch.setenv("AGENTLAB_CASE_RETRIEVAL", "1")
    case, inc, actor = reviewed_source
    add_period(case)
    admin = await auth_env.turn_on_local("manager")
    try:
        worker = await auth_env.make_user(actor, "builder")
        async with aclosing(await auth_env.login(actor)) as author:
            source, = (await get_cases(author))["sources"]
            payload = {**review_body(source), "basis": "PRIVATE_REVIEW_NOTE"}
            r = await submit(author, f"/incidents/{inc.id}/cases", payload)
            assert r.is_success, r.text
            yield case, admin, author, worker, r.json()
    finally:
        await admin.aclose()
        await auth_env.reset()


async def approve(admin, author, draft):
    pending = await act(author, draft, "submit")
    assert pending.is_success, pending.text
    approved = await act(admin, pending.json(), "approve")
    assert approved.is_success, approved.text
    assert approved.json()["state"] == "approved"
    return approved.json()


async def test_recommendation_rechecks_scope_cause_time_actor_and_retirement(draft_case, monkeypatch):
    case, admin, author, worker, draft = draft_case
    before = await later_run(author, draft["source"])
    assert (await recall(author, before)).json()["items"] == []
    cutoff = utcnow()
    published = await approve(admin, author, draft)
    assert published["revision"] == 3
    assert (await recall(author, before)).json()["items"] == []
    target = await later_run(author, draft["source"])
    other = await later_run(author, draft["source"], "F02")
    r = await recall(author, target)
    assert "PRIVATE_REVIEW_NOTE" not in r.text
    item, = r.json()["items"]
    assert item["kind"] == "historical_method" and item["requires_current_evidence"] is True
    assert item["similarities"] and item["differences"]
    assert set(item["tool_suggestions"]) == {"drill_dimension", "inspect_events"}
    assert (await recall(admin, other)).json()["items"] == []
    assert (await recall(admin, draft["source"]["run_id"])).json()["items"] == []
    from app.monitoring.case_search import recommend_methods
    async with SessionLocal() as db:
        actor = Principal(username=worker.username, user_id=worker.id, role="builder", mode="local", verified=True)
        assert not await recommend_methods(db, run_id=target, principal=actor, as_of=cutoff)
        assert not await recommend_methods(db, run_id=target, principal=actor, as_of=utcnow(),
                                           execution_principal=Principal(username="absent", role="user", mode="local"))
        assert not await recommend_methods(db, run_id=target, principal=actor, as_of=datetime.now())
    monkeypatch.setenv("AGENTLAB_CASE_RETRIEVAL", "0")
    assert (await recall(author, target)).json()["items"] == []
    monkeypatch.setenv("AGENTLAB_CASE_RETRIEVAL", "1")
    monkeypatch.setenv("AGENTLAB_DISABLED_CASE_REASONS", "mix")
    assert not (await recall(author, target)).json()["items"]
    monkeypatch.delenv("AGENTLAB_DISABLED_CASE_REASONS")
    assert (await recall(author, target)).json()["items"]
    retired = await act(admin, published, "retire")
    assert retired.is_success and retired.json()["state"] == "retired"
    assert not (await recall(author, target)).json()["items"]


async def test_source_correction_blocks_publication_and_recall(draft_case):
    case, admin, author, worker, draft = draft_case
    published = await approve(admin, author, draft)
    current = await later_run(admin, draft["source"])
    assert (await recall(admin, current)).json()["items"]
    case.change(B, 1)
    await case.tick(C, 11, B)
    assert not (await recall(admin, current)).json()["items"]
    assert (await act(admin, published, "retire")).status_code in (404, 409)


@pytest.mark.parametrize("action", ["resolve", "close"])
async def test_closing_incident_preserves_review_until_reopened(draft_case, action):
    case, admin, author, _, draft = draft_case
    incident = await case.incident()
    path = ROUTE + f"/incidents/{incident.id}/actions"
    closed = await author.post(path, json={
        "expected_revision": incident.revision, "action": action, "reason": "处置完成，已交接",
    })
    assert closed.is_success and closed.json()["state"] == "closed"
    queue = await get_cases(author)
    assert not queue["sources"]
    assert queue["items"] == [draft]
    await approve(admin, author, draft)
    next_run = await later_run(author, draft["source"])
    assert (await recall(author, next_run)).json()["items"]
    reopened = await author.post(path, json={
        "expected_revision": closed.json()["revision"], "action": "reopen", "reason": "原依据更正",
    })
    assert reopened.is_success
    assert not (await get_cases(author))["items"]
    assert not (await recall(admin, next_run)).json()["items"]


@pytest.mark.parametrize("action", ["resolve", "close"])
async def test_data_issue_on_closure_stops_method_reuse(draft_case, action):
    case, admin, author, _, draft = draft_case
    await approve(admin, author, draft)
    incident = await case.incident()
    closed = await author.post(ROUTE + f"/incidents/{incident.id}/actions", json={
        "expected_revision": incident.revision, "action": action, "reason": "发现口径有误",
        "data_issue_flag": True,
    })
    assert closed.is_success
    assert not (await get_cases(author))["items"]
    assert not (await recall(admin, await later_run(author, draft["source"]))).json()["items"]


async def test_review_reopened_and_impostor_do_not_reuse_method(draft_case):
    case, admin, author, _, draft = draft_case
    await approve(admin, author, draft)
    current = await later_run(admin, draft["source"])
    await auth_env.make_user("stranger", "builder")
    async with aclosing(await auth_env.login("stranger")) as other:
        assert not (await recall(other, current)).json()["items"]
    inc = await case.incident()
    response = await author.post(ROUTE + f"/incidents/{inc.id}/actions", json={
        "expected_revision": inc.revision, "action": "reopen", "reason": "原现场依据更正",
    })
    assert response.is_success
    assert not (await recall(admin, current)).json()["items"]


async def test_new_workspace_and_definition_prevent_even_ranking(draft_case, monkeypatch):
    from app.data.semantic_metrics import get_metric
    from app.monitoring import case_search

    case, admin, author, worker, draft = draft_case
    await approve(admin, author, draft)
    current = await later_run(author, draft["source"])
    assert (await recall(author, current)).json()["items"]

    def must_not_rank(*args):
        raise AssertionError("cross-domain or wrong-version candidate participated in ranking")

    monkeypatch.setattr(case_search, "_suggestion", must_not_rank)
    async with SessionLocal() as db:
        metric = await get_metric(db, draft["source"]["metric_key"])
        metric.owner_workspace_id = "other-organization"
        await db.commit()
        same_names = await later_run(author, draft["source"])
        assert not (await recall(author, same_names)).json()["items"]
        assert not (await recall(author, current)).json()["items"]
        metric.owner_workspace_id = None
        metric.version += 1
        await db.commit()
        new_definition = await later_run(author, draft["source"])
        assert not (await recall(author, new_definition)).json()["items"]


async def test_rejected_explanation_is_only_a_counterexample(draft_case):
    case, admin, author, worker, initial = draft_case
    source, = (await get_cases(author))["sources"]
    payload = {**review_body(source), "verdict": "rejected", "basis": "REJECTED_PRIVATE_TEXT"}
    r = await submit(author, f"/incidents/{source['incident_id']}/cases", payload, "reject-evidence")
    assert r.is_success
    await approve(admin, author, r.json())
    target = await later_run(author, source)
    response = await recall(author, target)
    item, = response.json()["items"]
    assert item["kind"] == "historical_counterexample"
    assert item["tool_suggestions"] == ["inspect_counter_examples"]
    assert "REJECTED_PRIVATE_TEXT" not in response.text
    assert (await act(author, initial, "submit")).status_code == 409


async def test_retired_during_candidate_read_is_never_returned(draft_case, monkeypatch):
    from app.monitoring import case_search

    case, admin, author, worker, draft = draft_case
    published = await approve(admin, author, draft)
    target = await later_run(author, draft["source"])
    original = case_search.check_dependency
    checked = []

    async def interleaved(*args, **kwargs):
        await original(*args, **kwargs)
        if not checked:
            response = await act(admin, published, "retire")
            assert response.is_success
            checked.append(True)

    monkeypatch.setattr(case_search, "check_dependency", interleaved)
    assert not (await recall(author, target)).json()["items"]
    assert checked
