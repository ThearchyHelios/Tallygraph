"""Business readers change several conditions without retyping the original question."""
import os

import pytest
from sqlalchemy import select

from app.chat import meaning
from app.core.artifact_store import load
from app.db.models import Artifact
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _check(session, turn, day, code, expected):
    assert turn["run_id"] and turn["meta"].get("queries") == 1, turn["answer"]
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
        assert turn["meta"]["intent"]["kind"]
    scope = turn["meta"]["questionScope"]
    assert scope["start"] == scope["end"] == f"2026-12-{day}"
    assert scope.get("metric_version") == 1
    assert "L_A" not in str(scope) and "L_B" not in str(scope)
    snapshot = load((await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert snapshot["rows"] == [[expected]]
    assert scope["start"] in snapshot["sql"] and "valid" in snapshot["sql"]
    assert (snapshot[meaning.OPTION].get("metric_filters") or {}) in (
        ({"site": code}, *({"site": code + label} for label, *_ in SCENES)) if code else ({},))
    for name, raw in (("1050", "L_A"), ("1051", "L_B")):
        assert (raw in snapshot["sql"]) == (("1050" if code == "高新城" else code) == name)
    assert str(expected) in turn["answer"]


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_change_two_conditions_then_retry_clear_and_undo(iso_env, daily_objects):
    session, *_ = iso_env
    ask, label, metric, value = daily_objects
    original = await ask(f"1050{label}12月21日的{metric}是多少？")
    await _check(session, original, 21, "1050", 1 if label == "网点" else 92)
    changed = await ask(f"那12月22日换成1051{label}呢？", follow=True)
    await _check(session, changed, 22, "1051", 1 if label == "网点" else 97)
    invalid = await ask(f"换成1050{label}，只看夜班", follow=True)
    await _assert_asked(invalid)
    recovered = await ask("那高新城呢？", follow=True)
    await _check(session, recovered, 22, "高新城", value)
    cleared = await ask(f"不限制{label}了", follow=True)
    await _check(session, cleared, 22, None, {"门店": 249, "网点": 3, "工厂": 83}[label])
    undone = await ask("撤销上一次修改", follow=True)
    await _check(session, undone, 22, "高新城", value)
    earlier = await ask("再撤销一次", follow=True)
    await _check(session, earlier, 22, "1051", 1 if label == "网点" else 97)
    reset = await ask("重新开始", follow=True)
    await _assert_asked(reset)
    await _assert_asked(await ask("那1050呢？", follow=True))
