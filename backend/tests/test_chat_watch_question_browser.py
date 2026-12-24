"""Start with a typed question and save a version through the actual monitoring editor."""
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
from app.db.models import ConversationTurn, RunEvent
from app.db.models_identity import User
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_tracks_a_result_from_the_answer(iso_env, daily_objects, monkeypatch):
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
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "watch-question" / label
    out.mkdir(parents=True, exist_ok=True)
    grouped = label == "门店"
    question = f"帮我看下12月22日的{term}，按{label}分组" if grouped else f"1050{label} 12月22日的{term}是多少？"
    try:
        await _run_browser(out, metric.source_id, json.dumps(dict(question=question, label=label,
                           value=expected, grouped=grouped)), script="check-watch-question.mjs")
    finally:
        await platform_jobs.shutdown()
    turn = (await session.scalars(select(ConversationTurn))).one()
    assert turn.status == "done" and turn.question == question and turn.run_id
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn.meta["usage"]["copilot"]["output_tokens"] > 0
        records = await session.scalars(select(RunEvent.data).filter_by(run_id=turn.run_id, type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in records)
    watch = (await session.scalars(select(MetricWatch))).one()
    assert watch.state == "draft" and watch.owner == "reader" and not watch.active_version
    pinned = (await session.scalars(select(MetricWatchVersion))).one()
    assert pinned.metric_version == metric.version and pinned.metric_key == metric.key
    if grouped:
        target = pinned.rule_config["monitoring_target"]
        assert target["mode"] == "per_object" and target["new_object_policy"] == "require_approval"
        assert {o["site"] for o in target["object_snapshot"]} == {"L_A", "L_B"}
    else:
        assert pinned.scope == {"site": "L_A"}
