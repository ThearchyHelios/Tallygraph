"""Change a date and object, refresh, undo, and explicitly end a question chain."""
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
from app.db.models import ConversationTurn, RunEvent
from app.db.models_identity import User
from app.db.models_metrics import SemanticMetric
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_resumes_and_undoes_a_change_after_reload(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    _, label, term, expected = daily_objects
    now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    reader = await session.scalar(select(User).filter_by(username="reader"))
    password = uuid4().hex
    reader.password_hash = hash_password(password)
    await session.commit()
    monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
    metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "question-state" / label
    out.mkdir(parents=True, exist_ok=True)
    action = {"工厂": "diagnose", "门店": "correct", "网点": "watch"}[label]
    await _run_browser(out, metric.source_id, json.dumps(dict(
        action=action, label=label, term=term, original=1 if label == "网点" else 92,
        switched=1 if label == "网点" else 97,
    )), script="check-question-state.mjs")
    turns = list(await session.scalars(select(ConversationTurn).order_by(ConversationTurn.seq)))
    assert len(turns) == 5 and all(turn.status == "done" for turn in turns)
    assert not turns[-1].run_id and "清空" in turns[-1].answer
    assert turns[1].meta["answerAction"] == dict(kind=action, turnId=turns[0].id, runId=turns[0].run_id)
    assert not turns[1].run_id
    assert len({t.run_id for t in turns if t.run_id}) == 3
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        for turn in turns[:-1]:
            assert turn.meta["usage"]["copilot"]["output_tokens"] > 0
            if not turn.run_id:
                continue
            events = await session.scalars(select(RunEvent.data).filter_by(run_id=turn.run_id, type="llm.end"))
            assert any(model in e["model"] and e["output_tokens"] for e in events)
