"""Correct a scoped answer using only the production chat and directory controls."""
from datetime import datetime
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth.passwords import hash_password
from app.chat import job
from app.core.bg_jobs import platform_jobs
from app.db.models import AuditEvent, ConversationTurn
from app.db.models_identity import User
from app.db.models_metrics import SemanticMetric
from tests.test_chat_answer_definitions import _checked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["manufacturing", "retail", "logistics"])
async def test_reader_and_maintainer_correct_the_definition_used_by_an_answer(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    _, label, term, value = daily_objects
    now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    password = uuid4().hex
    for user in await session.scalars(select(User).where(User.username.in_(["reader", "builder"]))):
        user.password_hash = hash_password(password)
    await session.commit()
    monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "answer-definitions" / label
    out.mkdir(parents=True, exist_ok=True)
    question = f"1050{label}12月22日的{term}是多少？"
    payload = dict(question=question, metric=metric.name, expected=f"{value}{metric.unit}",
                   suggestion=f"用于核对{label}日报中的有效记录")
    try:
        await _run_browser(out, metric.source_id, json.dumps(payload), script="check-answer-definitions.mjs")
    finally:
        await platform_jobs.shutdown()
    turn = (await session.scalars(select(ConversationTurn))).one()
    assert turn.status == "done" and turn.question == question and payload["expected"] in turn.answer.replace(" ", "")
    bindings = await _checked(session, dict(run_id=turn.run_id, meta=turn.meta, answer=turn.answer))
    decisions = await session.scalars(select(AuditEvent).filter_by(subject_kind="business_definition")
                                     .order_by(AuditEvent.at, AuditEvent.id))
    request, publication, reversal = decisions.all()
    assert request.action == "definition.submit" and request.actor == "reader"
    assert publication.actor == reversal.actor == "builder" and publication.data["proposal_id"] == request.id
    assert request.data["answer_origin"] == publication.data["answer_origin"] == dict(
        ref=bindings["reported_value"]["definition_ref"], run_id=turn.run_id, turn_id=turn.id, edition=1, revision_number=0)
    assert publication.data["after"]["definition"] == payload["suggestion"]
    assert reversal.data["restore_id"] == publication.id and not reversal.data["after"]
