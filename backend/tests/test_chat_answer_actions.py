"""Ask for business actions in the same conversation without issuing another data query."""
import pytest
from sqlalchemy import delete, select

from app.db.models import CaliberWriteRequest, Run
from app.db.models_apps import AppGrant
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from app.db.models_plans import PlanRun
from tests.test_chat_intent_followup import _check_followup, _check_second_turn
from tests.test_chat_object_questions import SCENES, _assert_result, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


ACTIONS = [
    ("那为什么变少了？", "diagnose"),
    ("帮我监控这个结果", "watch"),
    ("我想纠正这个口径", "correct"),
]


async def _no_side_effects(session, original, action):
    assert not action["run_id"] and action["answer"], action
    assert not action["meta"].get("queries") and not action["meta"].get("evidence")
    assert set(await session.scalars(select(Run.id))) == {original["run_id"]}
    assert not await session.scalar(select(PlanRun.id))
    assert not await session.scalar(select(MetricWatch.id))
    assert not await session.scalar(select(CaliberWriteRequest.id))
    version = await session.scalar(select(SemanticMetric.version).filter_by(key="reported_value"))
    assert version == original["meta"]["questionScope"]["metric_version"]


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_requests_actions_then_changes_only_the_object(iso_env, daily_objects):
    session, _, _ = iso_env
    ask, label, metric, value = daily_objects
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    last = first
    for question, kind in ACTIONS:
        action = await ask(question, follow=True)
        _check_second_turn(last, action)
        await _no_side_effects(session, first, action)
        assert action["meta"].get("answerAction") == {
            "kind": kind, "turnId": first["id"], "runId": first["run_id"],
        }, action["answer"]
        last = action

    changed = await ask("那1051呢？", follow=True)
    _check_second_turn(last, changed)
    assert "answerAction" not in changed["meta"] and changed["run_id"] != first["run_id"]
    await _check_followup(session, changed, first["meta"]["questionScope"], 22, 1 if label == "网点" else 97)


@pytest.mark.parametrize(("daily_objects", "question"), [
    (scene, question) for scene, (question, _) in zip(SCENES, ACTIONS, strict=True)
], indirect=["daily_objects"], ids=["diagnose", "watch", "correct"])
async def test_revoked_reader_cannot_start_an_action_from_an_old_answer(iso_env, daily_objects, question):
    session, _, _ = iso_env
    ask, label, metric, value = daily_objects
    first = await ask(f"1050{label}12月22日的{metric}是多少？")
    await _assert_result(session, first, metric, value, year=2026)
    await session.execute(delete(AppGrant).where(AppGrant.principal == "reader"))
    await session.commit()
    blocked = await ask(question, follow=True)
    await _no_side_effects(session, first, blocked)
    assert not blocked["meta"].get("answerAction")
    assert all(term not in blocked["answer"] for term in (first["id"], first["run_id"], "1050", "L_A"))
    assert any(term in blocked["answer"] for term in ("重新", "授权", "权限", "无法继续")), blocked["answer"]


@pytest.mark.parametrize("text", ["撤销上一次修改", "重新开始", "那1051呢？", "取消比较", "不限制门店了"])
def test_model_action_cannot_override_an_explicit_business_edit(text):
    from app.chat import answer_actions, intent

    for kind in ("diagnose", "watch", "correct"):
        reading = intent.Reading(kind=kind, cue=text)
        assert answer_actions.offer(None, text, reading) is None
