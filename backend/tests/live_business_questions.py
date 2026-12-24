"""Real-provider browser verification of a reader's follow-up and chosen attribution target."""
import json
import os
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth import remember_settings
from app.chat import job
from app.core import artifact_store
from app.core.bg_jobs import platform_jobs
from app.db.base import SessionLocal
from app.db.models import ConversationTurn, Run, RunEvent
from app.decision import install_platform_decision_ports
from app.engine.evidence_reader import read_sealed
from app.engine.runner import run_manager
from tests.fakes import auth_env
from tests.test_chat_metric_set import setup_metrics
from tests.test_definition_guide import CASES
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser
from tests.watch_browser_provider import configure_watch_provider


@pytest.mark.parametrize("scene", CASES, ids=lambda c: c[0])
async def test_followup_then_choose_attribution(iso_env, scene, monkeypatch):
    session, _, tmp = iso_env
    industry, name, *_ = scene
    install_platform_decision_ports()
    source, primary, other = await setup_metrics(iso_env, scene)
    model = os.environ["AGENTLAB_WATCH_LIVE_MODEL"]
    await configure_watch_provider(session, model)
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "followup" / industry
    out.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        stack.callback(remember_settings, {})
        admin = await auth_env.turn_on_local(admin="editor", password=uuid4().hex)
        stack.push_async_callback(admin.aclose)
        password = uuid4().hex
        await auth_env.make_user("reader", "user", password=password)
        assert (await admin.put("/api/auth/settings", json={"user_can_chat": True})).status_code == 200
        monkeypatch.setenv("AGENTLAB_WORK_LOGIN", password)
        await run_manager.setup()
        stack.push_async_callback(run_manager.shutdown)
        stack.push_async_callback(job.shutdown)
        stack.push_async_callback(platform_jobs.shutdown)
        data = json.dumps(dict(source=source, primary=primary, name=name, other=other))
        await _run_browser(out, industry, data, script="check-business-questions.mjs")
        proof = []
        async with SessionLocal() as db:
            turns = (await db.scalars(select(ConversationTurn).order_by(ConversationTurn.created_at))).all()
            assert len(turns) == 2 and turns[0].conversation_id == turns[1].conversation_id
            for turn, depth, day, amount in zip(turns, ("deep", "fast"), ("2026-12-20", "2026-12-21"),
                                                (53, 71), strict=True):
                assert turn.status == "done" and not turn.error and turn.meta["depth"] == depth
                assessment = turn.meta["assessment"]
                assert assessment["purpose"] == "answer" and assessment["snapshots"] == 2
                assert assessment["status"] == "sourced" and not assessment["independently_verified"]
                assert not assessment["may_alert"] and not assessment["may_publish"]
                run = await db.get(Run, turn.run_id)
                assert run.status == "succeeded" and run.started_by == "reader"
                calls = [e.data["model"] for e in await db.scalars(
                    select(RunEvent).filter_by(run_id=run.id, type="llm.end"))]
                assert calls and set(calls) == {model}
                verified = await admin.get(f"/api/runs/{run.id}/verify")
                assert verified.status_code == 200 and verified.json()["ok"]
                record = await read_sealed(run.id)
                assert record.trusted and len(record.query_records) == turn.meta["queries"] == 2
                expected = {name: 1, other: amount} if industry == "subscriptions" else {name: amount, other: 1}
                for event in record.query_records:
                    snapshot = artifact_store.load(event["artifact"])
                    scope = snapshot["question_scope"]
                    assert scope["start"] == scope["end"] == day and scope["metric_version"] == 1
                    assert snapshot["rows"] == [[expected.pop(scope["metric_name"])]]
                assert not expected
                proof.append(dict(depth=depth, date=day, answer=turn.answer, calls=calls, verified=True))
            tree, = turns[-1].meta["attribution_trees"]
            assert tree["evidence_status"] == "observation_only"
            assert tree["metric_key"] == "other_total" and tree["metric_name"] == other
            assert tree["base_period"] == "2026-12-20" and tree["target_period"] == "2026-12-21"
            (out / "proof.json").write_text(json.dumps(dict(turns=proof, target=other), ensure_ascii=False))
