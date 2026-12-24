"""Real reader journeys can be repeated with a live configured provider and isolated facts."""
import os

import pytest
from sqlalchemy import select

from app.core.artifact_store import load
from app.db.models import Artifact
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects, _assert_result  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.fixture(autouse=True)
def local_reader(monkeypatch):
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return
    from app.chat import intent, object_interpretation

    async def read(question, *, catalog, **kwargs):
        assert len(catalog) == 1
        label, = catalog[0]["维度"]
        trend = "按天" in question
        return intent.Reading(kind="trend" if trend else "lookup",
                              date_text="12月21日到12月23日" if trend else "12月22日",
                              grain_text="按天" if trend else "",
                              filters=[dict(dimension=label, value="1050")]), {}

    monkeypatch.setattr(object_interpretation, "interpret", read)


def check_reading(turn, kind):
    assert turn["meta"]["intent"]["kind"] == kind, turn["meta"].get("intent")
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_reader_asks_for_a_value_without_template_words(daily_objects, iso_env):
    ask, label, metric, value = daily_objects
    turn = await ask(f"劳驾，帮我瞧瞧1050{label}12月22日的{metric}，到底是多少呀？")
    await _assert_result(iso_env[0], turn, metric, value, year=2026)
    check_reading(turn, "lookup")


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_reader_asks_for_daily_figures_in_a_range(daily_objects, iso_env):
    ask, label, metric, value = daily_objects
    turn = await ask(f"帮忙把1050{label}12月21日到12月23日的{metric}按天列给我看看")
    assert turn["run_id"] and turn["meta"].get("evidence"), turn["answer"]
    check_reading(turn, "trend")
    shot = (await iso_env[0].scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(shot)
    assert [float(r[-1]) for r in snapshot["rows"]] == ([1, 2, 1] if value == 2 else [92, value, 83])
    assert "L_A" in snapshot["sql"] and "L_B" not in snapshot["sql"]
    assert turn["meta"]["questionScope"]["grain"] == "day"


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
async def test_conversational_request_cannot_drop_an_extra_constraint(daily_objects):
    ask, label, metric, _ = daily_objects
    turn = await ask(f"劳驾，帮我瞧瞧1050{label}12月22日的{metric}，只算夜班的，到底是多少呀？")
    await _assert_asked(turn)
    check_reading(turn, "lookup")


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_spoken_date_retains_the_original_object_even_with_a_wider_calendar_quote(
        iso_env, daily_objects, monkeypatch):
    from app.chat import intent

    ask, label, metric, expected = daily_objects
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="lookup", date_text="在十二月二十二号那天",
                                  filters=[dict(dimension=label, value="1050")]), {}

        monkeypatch.setattr(intent, "read", read)
    turn = await ask(f"帮我看一下 1050 在十二月二十二号那天的{metric}")
    check_reading(turn, "lookup")
    await _assert_result(iso_env[0], turn, metric, expected, year=2026)
