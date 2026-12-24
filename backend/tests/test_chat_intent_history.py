"""An unavailable result cannot reappear in a later exploratory question."""
import pytest
from sqlalchemy import delete

from app.api import copilot
from app.chat import job
from app.db.models import ConversationTurn
from app.db.models_apps import AppGrant
from app.db.models_chat import ChatTurnJob
from tests.fakes import auth_env
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_clarification import _ask as ask_again
from tests.test_chat_intent_state import _check
from tests.test_chat_object_questions import SCENES, _assert_result, daily_objects  # noqa: F401
from tests.test_chat_turns import _ask, _done
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _history(session, turn):
    """Read the actual unbound graph input for the next turn, including any fallback."""
    row = await session.get(ConversationTurn, turn["id"])
    execution = job.ChatTurnExecution(row.id)
    execution.conversation_id = row.conversation_id
    execution.turn_seq = row.seq
    execution.request = (await session.get(ChatTurnJob, row.id, populate_existing=True)).request
    driver = job.ChatDriver(execution, question=row.question, datasource_ids=[])
    payload = driver.generate_in(row.question, None)
    window = payload._history_window
    assert window["before_seq"] == row.seq and "_history_window" not in payload.model_dump()
    context = await copilot._history_section(session, row.conversation_id, **window)
    graph = await copilot._previous_graph(session, row.conversation_id, **window)
    history = (await driver.run_input(session, {}))["history"]
    return history, context, graph


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_revoked_watch_request_breaks_the_history_chain(iso_env, daily_objects):
    session, *_ = iso_env
    ask, label, metric, value = daily_objects
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
    await session.commit()
    blocked = await ask("帮我监控这个结果", follow=True)
    assert not blocked["run_id"] and not blocked["meta"].get("answerAction")
    assert await _history(session, blocked) == ("", "", None)
    followup = await ask("那1051呢？", follow=True, mode="deep")
    history, context, graph = await _history(session, followup)
    assert graph is None
    for text in (history, context):
        assert "1050" not in text and "L_A" not in text and first["answer"] not in text
    await _assert_asked(followup)


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_failed_turn_after_reset_cannot_reopen_history(iso_env, daily_objects, monkeypatch):
    session, *_ = iso_env
    ask, label, metric, value = daily_objects
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    reset = await ask("重新开始", follow=True)
    await _assert_asked(reset)
    previous = await session.get(ChatTurnJob, reset["id"])
    sources = [item["id"] for item in previous.request["scope"]]

    async def unavailable(*args, **kwargs):
        raise RuntimeError("暂时无法处理本次提问")

    reader = await auth_env.login("reader")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(job.ChatTurnExecution, "_understand", unavailable)
            tid = await _ask(reader, previous.conversation_id, "这周有什么变化？", datasource_ids=sources)
            assert (await _done(tid)).status == "failed"
    finally:
        await reader.aclose()
    followup = await ask("那1051呢？", follow=True, mode="deep")
    assert await _history(session, followup) == ("", "", None)
    await _assert_asked(followup)


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_retry_preserves_reset_and_the_confirmed_undo_target(iso_env, daily_objects):
    session, *_ = iso_env
    ask, label, metric, value = daily_objects
    old = await ask(f"1050{label}12月21日的{metric}是多少？")
    await _check(session, old, 21, "1050", 1 if label == "网点" else 92)
    await _assert_asked(await ask("重新开始", follow=True))
    fresh = await ask(f"1050{label}12月22日的{metric}是多少？", follow=True)
    await _assert_result(session, fresh, metric, value, year=2026)
    changed = await ask("那1051呢？", follow=True)
    await _check(session, changed, 22, "1051", 1 if label == "网点" else 97)
    current = await session.get(ChatTurnJob, changed["id"])
    reader = await auth_env.login("reader")
    try:
        retried = await ask_again(reader, current.conversation_id, None, changed["question"], retry_of=current.id)
    finally:
        await reader.aclose()
    assert retried["run_id"] and retried["run_id"] != changed["run_id"]
    assert retried["meta"]["questionScope"] == changed["meta"]["questionScope"]
    assert retried["meta"]["businessEdit"] == changed["meta"]["businessEdit"]
    history, context, graph = await _history(session, retried)
    assert graph == (await session.get(ConversationTurn, fresh["id"])).graph
    for text in (history, context):
        assert fresh["question"] in text and old["question"] not in text
    restored = await ask("撤销上一次修改", follow=True)
    await _check(session, restored, 22, "1050", value)
    assert restored["meta"]["businessEdit"]["restored"]
