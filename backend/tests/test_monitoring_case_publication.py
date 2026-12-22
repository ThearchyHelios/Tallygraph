"""Publication versions, independent review, retirement and harmful-method suppression."""
from __future__ import annotations

from contextlib import aclosing

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models_monitoring_cases import CaseRevision
from tests.fakes import auth_env
from tests.test_monitoring_case_search import act, approve, draft_case, later_run, recall  # noqa: F401
from tests.test_monitoring_cases import (  # noqa: F401
    ROUTE, get_cases, review_body, reviewed_source, submit, watch_case,
)


async def test_independent_review_history_and_rollback(draft_case):
    _, admin, author, worker, draft = draft_case
    assert (await act(admin, draft, "approve")).status_code == 409
    pending = (await act(author, draft, "submit")).json()
    assert (await act(author, pending, "approve")).status_code == 403
    rejected = (await act(admin, pending, "reject", reason="请收窄使用条件")).json()
    assert rejected["state"] == "draft" and rejected["revision"] == 3
    first = await approve(admin, author, rejected)
    revised = await act(author, first, "revise", method="另查结算水位", impact="减少重复核对")
    assert revised.is_success, revised.text
    second = await approve(admin, author, revised.json())
    assert (await act(admin, first, "retire")).status_code == 409
    assert second["method"] == "另查结算水位" and second["revision"] == 8
    roll = await act(admin, second, "restore")
    assert roll.is_success and roll.json()["method"] == first["method"] and roll.json()["revision"] == 9
    assert (await act(admin, second, "restore")).json() == roll.json()
    assert (await act(admin, second, "restore", reason="改变决定")).status_code == 409
    timeline = (await get_cases(admin))["history"][draft["case_id"]]
    assert [row["revision"] for row in timeline] == list(range(1, 10))
    assert timeline[-1]["restored_from"] == first["revision"] and timeline[2]["decision"] == "请收窄使用条件"
    assert not (await act(author, roll.json(), "restore")).is_success
    async with SessionLocal() as db:
        assert len((await db.scalars(select(CaseRevision))).all()) == 9


async def test_independent_approval_rejects_author_with_admin_role(draft_case):
    _, admin, author, worker, draft = draft_case
    pending = (await act(author, draft, "submit")).json()
    assert (await admin.patch("/api/users/" + worker.id, json={"role": "admin"})).is_success
    async with aclosing(await auth_env.login(worker.username)) as promoted:
        r = await act(promoted, pending, "approve")
        assert r.status_code == 403 and r.json()["code"] == "independent_review_required"


async def test_harmful_feedback_removes_poisoned_method_for_later_runs(draft_case):
    case, admin, author, worker, draft = draft_case
    approved = await approve(admin, author, draft)
    current = await later_run(author, draft["source"])
    other = await later_run(author, draft["source"], "F02")
    path = f"/cases/{draft['case_id']}/feedback"
    body = dict(expected_revision=approved["revision"], run_id=current, rating="misleading", decision="对照期不具代表性")
    assert (await submit(author, path, {**body, "run_id": other}, "wrong-target")).status_code == 409
    assert (await submit(admin, path, {**body, "rating": "helpful"}, "positive")).is_success
    assert (await recall(author, current)).json()["items"]
    result = await submit(author, path, body, "negative")
    assert result.is_success and result.json()["state"] == "retired"
    assert (await submit(author, path, body, "negative")).json() == result.json()
    assert (await submit(author, path, {**body, "rating": "unhelpful"}, "negative")).status_code == 409
    assert not (await recall(author, current)).json()["items"]
    assert not (await recall(author, await later_run(author, draft["source"]))).json()["items"]
    source, = (await get_cases(author))["sources"]
    duplicate = await submit(author, f"/incidents/{source['incident_id']}/cases", review_body(source), "copy")
    assert duplicate.is_success
    assert (await act(author, duplicate.json(), "submit")).status_code == 422


async def test_unknown_never_merits_publication(draft_case):
    _, admin, author, worker, draft = draft_case
    for verdict in ("invalid_data", "uncertain"):
        source, = (await get_cases(author))["sources"]
        body = {**review_body(source), "verdict": verdict, "reason_codes": []}
        result = await submit(author, f"/incidents/{source['incident_id']}/cases", body, verdict)
        assert result.is_success
        assert (await act(author, result.json(), "submit")).status_code == 422


async def test_expired_case_is_not_recommended_or_restored(draft_case, monkeypatch):
    from datetime import timedelta
    from app.db.base import utcnow
    from app.monitoring import case_publication, case_search, cases

    case, admin, author, _, draft = draft_case
    published = await approve(admin, author, draft)
    current = await later_run(author, draft["source"])
    assert (await recall(author, current)).json()["items"]
    after_expiry = utcnow() + timedelta(days=32)
    for module in (case_publication, case_search, cases):
        monkeypatch.setattr(module, "utcnow", lambda: after_expiry)
    assert not (await recall(author, current)).json()["items"]
    queue = await get_cases(admin)
    assert queue["items"][0]["state"] == "expired" and not queue["actions"][draft["case_id"]]
    assert (await act(admin, published, "restore")).status_code == 409
