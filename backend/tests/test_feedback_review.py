"""问数纠错先核对业务期望，再由有权限的人写入选定题集。"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select

from app.db.base import SessionLocal
from app.db.models import ConversationTurn
from app.db.models_eval import EvalCase, EvalSuite
from tests.test_chat_turns import _conversation, _row, people  # noqa: F401


@pytest.fixture
async def review(people):
    conv_id = await _conversation(people["uma"], "客户经营复核")
    async with SessionLocal() as session:
        turn = ConversationTurn(conversation_id=conv_id, seq=1, question="上月实收多少？",
                                answer="实收 250 元", status="done")
        suite = EvalSuite(name="支付数据复核")
        session.add_all([turn, suite])
        await session.commit()
        tid, sid = turn.id, suite.id
    try:
        yield people["uma"], people["bob"], tid, sid
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(EvalCase).where(EvalCase.suite_id == sid))
            await session.execute(delete(EvalSuite).where(EvalSuite.id == sid))
            await session.commit()


async def correct(user, tid, note="应剔除退款", reason="missing_filter"):
    r = await user.post(f"/api/chat/turns/{tid}/feedback",
                        json={"rating": "down", "reason": reason, "note": note})
    assert r.status_code == 200, r.text
    return r.json()["feedback"]


async def pending(builder, tid):
    r = await builder.get("/api/chat/turns/feedback-queue?limit=200")
    assert r.status_code == 200, r.text
    return any(x["turn_id"] == tid for x in r.json()["items"])


async def cases(sid):
    async with SessionLocal() as session:
        return list(await session.scalars(select(EvalCase).where(EvalCase.suite_id == sid)))


async def test_preview_is_pending_until_the_chosen_suite_contains_the_correction(review):
    user, builder, tid, sid = review
    fb = await correct(user, tid)
    url = f"/api/chat/turns/{tid}/distill"
    draft = (await builder.post(url, json={})).json()
    assert draft["is_bad_case"] and not draft["saved_case"]
    assert draft["eval_case_draft"]["gold"] is None
    assert draft["eval_case_draft"]["datasource_ids"] == []
    assert draft["metric_patch"] is None and draft["entity_patch"] is None
    assert await pending(builder, tid)
    assert not await cases(sid)
    body = {"save_to_suite_id": sid, "expected_submitted_at": fb["submitted_at"]}
    r = await builder.post(url, json=body)
    assert r.status_code == 200, r.text
    saved = r.json()["saved_case"]
    assert saved["id"] and saved["suite_id"] == sid
    assert saved["gold"] is None and "bad_case" in saved["tags"]
    assert saved["trial"]["status"] == "ok"
    assert saved["expectations"][0]["points"] == ["应剔除退款"]
    assert "250" not in str(saved["expectations"])
    assert not await pending(builder, tid)
    async with SessionLocal() as session:
        await session.execute(delete(EvalCase).where(EvalCase.id == saved["id"]))
        await session.commit()
    assert await pending(builder, tid)


async def test_correction_review_needs_builder_and_current_feedback(review):
    user, builder, tid, sid = review
    fb = await correct(user, tid)
    url = f"/api/chat/turns/{tid}/distill"
    body = {"save_to_suite_id": sid, "expected_submitted_at": fb["submitted_at"]}
    for req in [{}, body]:
        assert (await user.post(url, json=req)).status_code == 403
    assert (await user.get("/api/chat/turns/feedback-queue")).status_code == 403
    await correct(user, tid, "应按到账日确认收入", "wrong_caliber")
    r = await builder.post(url, json=body)
    assert r.status_code == 409, r.text
    assert await pending(builder, tid) and not await cases(sid)
    assert (await _row(tid)).meta["feedback"]["note"] == "应按到账日确认收入"


async def test_repeat_submission_and_simultaneous_review_do_not_duplicate_the_case(review):
    user, builder, tid, sid = review
    fb = await correct(user, tid)
    url = f"/api/chat/turns/{tid}/distill"
    body = {"save_to_suite_id": sid, "expected_submitted_at": fb["submitted_at"]}
    both = await asyncio.gather(*(builder.post(url, json=body) for _ in range(2)))
    assert all(r.status_code == 200 for r in both), [r.text for r in both]
    saved, = await cases(sid)
    assert {r.json()["saved_case"]["id"] for r in both} == {saved.id}
    same = await correct(user, tid)
    assert same["saved_suite_id"] == sid and same["saved_case_id"] == saved.id
    assert same["submitted_at"] == fb["submitted_at"]
    retry = await builder.post(url, json=body)
    assert retry.json()["saved_case"]["id"] == saved.id
    assert len(await cases(sid)) == 1
    assert not await pending(builder, tid)


@pytest.mark.parametrize(("reason", "note"), [
    ("wrong_caliber", "应剔除退款"),
    ("missing_filter", "应剔除退款和作废记录"),
])
async def test_changed_correction_reopens_review_and_retains_the_old_case(review, reason, note):
    user, builder, tid, sid = review
    await correct(user, tid)
    url = f"/api/chat/turns/{tid}/distill"
    added = await builder.post(url, json={"save_to_suite_id": sid})
    assert added.status_code == 200, added.text
    changed = await correct(user, tid, note, reason)
    assert not changed["distilled"] and not changed.get("saved_case_id")
    assert await pending(builder, tid)
    old, = await cases(sid)
    assert old.expectations[0]["points"] == ["应剔除退款"]


async def test_archived_suite_does_not_drop_the_correction_or_mark_it_saved(review):
    user, builder, tid, sid = review
    await correct(user, tid)
    async with SessionLocal() as session:
        suite = await session.get(EvalSuite, sid)
        suite.archived = True
        await session.commit()
    fail = await builder.post(f"/api/chat/turns/{tid}/distill", json={"save_to_suite_id": sid})
    assert fail.status_code == 409
    assert not await cases(sid) and await pending(builder, tid)
    assert not (await _row(tid)).meta["feedback"].get("saved_case_id")


async def test_a_long_correction_keeps_the_last_condition_and_never_teaches_a_wrong_answer(review):
    user, builder, tid, sid = review
    note = "退款应在实际退回时扣除。" * 32 + "会员同一期间按账号去重"
    fb = await correct(user, tid, note)
    url = f"/api/chat/turns/{tid}/distill"
    saved = (await builder.post(url, json={"save_to_suite_id": sid})).json()["saved_case"]
    assert "".join(saved["expectations"][0]["points"]) == fb["note"]
    assert all(not e["required"] for e in saved["expectations"])
    assert saved["gold"] is None


async def test_pending_queue_filters_before_paging_past_recent_chats(review):
    user, builder, tid, _ = review
    await correct(user, tid)
    cid = (await _row(tid)).conversation_id
    async with SessionLocal() as session:
        later = [ConversationTurn(conversation_id=cid, seq=n, status="done", question=f"其他提问 {n}",
                                  meta={"v": 1}) for n in range(2, 505)]
        session.add_all(later)
        await session.commit()
        newest = later[-1].id
    await correct(user, newest, "开票日期不可替代到账日期")
    url = "/api/chat/turns/feedback-queue?reason=missing_filter&limit=1"
    first, second = [(await builder.get(f"{url}&offset={n}")).json() for n in (0, 1)]
    assert first["total"] >= 2 and first["total"] == second["total"]
    assert first["items"][0]["turn_id"] == newest
    assert second["items"][0]["turn_id"] == tid


@pytest.mark.parametrize("drop_suite", [False, True])
async def test_deleting_an_eval_reopens_both_the_receipt_and_queue(review, drop_suite):
    user, builder, tid, sid = review
    await correct(user, tid)
    res = await builder.post(f"/api/chat/turns/{tid}/distill", json={"save_to_suite_id": sid})
    case_id = res.json()["saved_case"]["id"]
    url = f"/api/evals/suites/{sid}" + ("" if drop_suite else f"/cases/{case_id}")
    response = await builder.delete(url)
    assert response.status_code == 204, response.text
    fb = (await _row(tid)).meta["feedback"]
    assert fb["note"] == "应剔除退款" and not fb.get("saved_case_id") and not fb.get("saved_suite_id")
    assert await pending(builder, tid)


async def test_turn_backfill_respects_the_existing_feedback_receipt(review):
    user, builder, tid, sid = review
    fb = await correct(user, tid)
    cid = (await _row(tid)).conversation_id
    path = f"/api/conversations/{cid}/turns/{tid}"
    # 旧客户端整块回填元数据时，可能根本不知道新反馈，或仍携带之前一份反馈。
    for meta in [{"ms": 1800}, {"ms": 1870, "feedback": {"rating": "up"}}]:
        r = await user.patch(path, json={"meta": meta})
        assert r.status_code == 200, r.text
        assert r.json()["meta"]["feedback"] == fb
        assert r.json()["meta"]["ms"] == meta["ms"]
        assert await pending(builder, tid)
    saved = await builder.post(f"/api/chat/turns/{tid}/distill", json={"save_to_suite_id": sid})
    case_id = saved.json()["saved_case"]["id"]
    r = await user.patch(path, json={"meta": {"feedback": fb}})
    assert r.json()["meta"]["feedback"]["saved_case_id"] == case_id
    assert not await pending(builder, tid)


async def test_eval_trial_rejection_leaves_no_case_and_preserves_pending_feedback(review, monkeypatch):
    from app.eval import gold

    user, builder, tid, sid = review
    fb = await correct(user, tid)

    async def fail(*args, **kwargs):
        return gold.GoldOutcome("failed", "", reason="期望的业务时区不可用")

    monkeypatch.setattr(gold, "compute_gold", fail)
    response = await builder.post(f"/api/chat/turns/{tid}/distill", json={"save_to_suite_id": sid})
    assert response.status_code == 422, response.text
    assert "期望的业务时区不可用" in response.text
    assert not await cases(sid)
    assert await pending(builder, tid)
    assert (await _row(tid)).meta["feedback"] == fb


async def test_correction_edited_during_trial_is_not_marked_saved(review, monkeypatch):
    from app.eval import gold

    user, builder, tid, sid = review
    fb = await correct(user, tid)
    original = gold.compute_gold

    async def edit_while_reviewing(*args, **kwargs):
        outcome = await original(*args, **kwargs)
        await correct(user, tid, "应按到账日期扣除退款")
        return outcome

    monkeypatch.setattr(gold, "compute_gold", edit_while_reviewing)
    response = await builder.post(f"/api/chat/turns/{tid}/distill",
                                  json={"save_to_suite_id": sid, "expected_submitted_at": fb["submitted_at"]})
    assert response.status_code == 409, response.text
    assert not await cases(sid) and await pending(builder, tid)
    assert (await _row(tid)).meta["feedback"]["note"] == "应按到账日期扣除退款"
