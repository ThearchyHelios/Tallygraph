"""Use business vocabulary to find an existing measure without silently substituting it."""
import os

import pytest
from sqlalchemy import select

from app.chat import intent
from app.core.artifact_store import load
from app.db.models import Artifact
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize(("daily_objects", "phrase"), [
    (SCENES[1], "实际收到的钱"),
    (SCENES[2], "已经签收的包裹数量"),
    (("服务站", "处理工单数", "处理工单数", "COUNT(*)", "单", 2), "处理了几张工单"),
], indirect=["daily_objects"])
async def test_reader_can_confirm_the_intended_measure(daily_objects, iso_env, phrase, monkeypatch):
    ask, label, metric, value = daily_objects
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="lookup", metrics=[metric], metric_text=phrase, date_text="12月22日"), {}
        monkeypatch.setattr(intent, "read", read)
    question = f"1050{label}12月22日{phrase}？"
    suggestion = await ask(question)
    await _assert_asked(suggestion)
    assert suggestion["meta"]["asked"]["options"] == [metric], suggestion["answer"]
    assert metric in suggestion["answer"] and "1050" in suggestion["answer"]
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert suggestion["meta"]["intent"]["kind"] == "lookup"
        assert suggestion["meta"]["usage"]["copilot"]["output_tokens"] > 0
    turn = await ask(metric, follow=True)
    assert turn["run_id"] and turn["meta"]["queries"] == 1, turn["answer"]
    assert f"{value}{turn['meta']['questionScope']['unit']}" in turn["answer"].replace(" ", "")
    assert turn["meta"]["questionScope"]["metric_name"] == metric
    snap = load((await iso_env[0].scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert snap["rows"] == [[value]]
    assert "2026-12-22" in snap["sql"] and "2026-12-23" in snap["sql"]
    assert "L_A" in snap["sql"] and "L_B" not in snap["sql"]


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_confirmation_does_not_hide_an_extra_scope(daily_objects, monkeypatch):
    ask, _, metric, _ = daily_objects
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="lookup", metrics=[metric], metric_text="实际收到的钱",
                                  date_text="12月22日"), {}
        monkeypatch.setattr(intent, "read", read)
    first = await ask("1050门店12月22日实际收到的钱，只有夜班的？")
    await _assert_asked(first)
    assert "夜班" in first["answer"]
    await _assert_asked(await ask(metric, follow=True))


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True)
async def test_misquoted_paraphrase_cannot_swallow_an_existing_business_member(daily_objects, monkeypatch):
    ask, _, metric, _ = daily_objects

    async def read(*args, **kwargs):
        return intent.Reading(kind="lookup", metrics=[metric], metric_text="高新城实际收到的钱",
                              date_text="12月22日"), {}

    monkeypatch.setattr(intent, "read", read)
    first = await ask("12月22日高新城实际收到的钱？")
    await _assert_asked(first)
    assert not first["meta"]["asked"]["options"]
    assert "高新城" in first["answer"] and "对象" in first["answer"]
