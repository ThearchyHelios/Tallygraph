"""Loss of final prose cannot invalidate an already verified query or disclose unverified values."""
import os

import pytest
from sqlalchemy import select

from app.chat import intent
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from app.engine.nodes import llm
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["manufacturing", "retail", "logistics"])
async def test_answer_timeout_after_verified_read_uses_only_sealed_results(iso_env, daily_objects, monkeypatch):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="lookup", filters=[dict(dimension=label, value="1050")],
                                  date_text="12月22日"), {}

        monkeypatch.setattr(intent, "read", read)
    attempts = []

    async def fail(*args, **kwargs):
        attempts.append(True)
        raise TimeoutError("private provider error 864301")

    monkeypatch.setattr(llm, "_invoke_streaming", fail)
    turn = await ask(f"1050{label} 12月22日的{term}是多少？", mode="fast")
    assert attempts == [True]
    assert turn["run_id"] and turn["meta"]["queries"] == 1 and turn["meta"]["evidence"]
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
    assert all(word in turn["answer"] for word in ("2026-12-22", "1050", str(expected)))
    assert "864301" not in turn["answer"] and "L_A" not in turn["answer"]
    snap = load((await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert snap["rows"] == [[expected]] and "L_A" in snap["sql"] and "L_B" not in snap["sql"]
    events = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="log"))
    assert any(e.get("code") == "settle_failed" for e in events)
