"""Check the hand-off to analytical tools separately from any claims about their results."""
from datetime import date
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.chat import intent, meaning, question_plan
from app.chat.job import ChatDriver
from app.chat.router import classify_question_depth
from app.db.models_metrics import SemanticMetric
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize(("daily_objects", "question", "kind", "cue"), [
    (SCENES[0], "照眼下的势头，TEEP 往后大概能到多少？", "forecast", "往后"),
    (SCENES[1], "收银台和银行记录的实收金额对不上，帮我找出不一致的单子", "reconcile", "对不上"),
    (SCENES[2], "签收件数和快递员人数之间有没有联系？", "correlation", "有没有联系"),
    (SCENES[0], "把停机时长减半的话，TEEP 会变成多少？", "scenario", "减半"),
    (SCENES[1], "为了提高实收金额，发满减券和打九折哪种更划算？", "decision", "更划算"),
], indirect=["daily_objects"], ids=["outlook", "payment", "staffing", "simulation", "promotion"])
async def test_colloquial_analysis_is_routed_without_replacing_it_by_a_single_measure(
        iso_env, daily_objects, question, kind, cue):
    session, _, _ = iso_env
    sid = await session.scalar(select(SemanticMetric.source_id).filter_by(key="reported_value"))
    await session.commit()
    with _acting("reader"):
        if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
            reading, usage = await intent.read(question, [sid], date(2026, 12, 24))
            assert usage["output_tokens"] and any(model in key for key in usage["by_model"])
        else:
            reading = intent.Reading(kind=kind, cue=cue)
        assert reading and reading.kind == kind and reading.cue and reading.cue in question, reading
        initial, _ = classify_question_depth(question, requested_depth="auto")
        depth, reason = intent.route(reading, initial, automatic=True, question=question)
        assert depth == "deep" and intent.DEEP[kind] in reason
        driver = ChatDriver(SimpleNamespace(conversation_id="a", turn_id="b", on_phase=None, request={}),
                            question=question, datasource_ids=[sid])
        plan = await question_plan.resolve(session, driver.subject, [sid], reading=reading)
        assert not plan.reason and not plan.reply and not meaning.bound(plan.scope), plan
        driver.reading, driver.question_scope = reading, plan.scope
        payload = driver.generate_in(question, None)
        assert payload._analysis_kind == kind
        assert payload.question == question and payload.datasource_ids == [sid]
        assert question in payload.instruction and intent.DEEP[kind] in payload.instruction
