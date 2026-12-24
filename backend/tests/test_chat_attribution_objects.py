"""Reader-visible attribution must retain the object from the sealed question."""
from contextlib import aclosing, closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import select

from app.chat import intent, meaning
from app.core.artifact_store import load
from app.core.bg_jobs import platform_jobs
from app.db.models import Artifact, ConversationTurn, Run
from app.db.models_ontology import CanonicalEntity
from tests.fakes import auth_env
from tests.test_chat_intent_compare_reply import _snapshot
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_modeling_sources_browser import _run_browser


def _reader(monkeypatch, label):
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return

    async def read(question, sources, day, *, context=None):
        return intent.Reading(kind="lookup", date_text="12月22日", filters=[dict(dimension=label, value="1050")]), {}

    monkeypatch.setattr(intent, "read", read)


def _business_only(response):
    assert response.status_code == 200, response.text
    hidden = ("L_A", "L_B", "biz_day", "valid =", "daily_reports", "answer_scope_ref")
    assert all(token not in response.text for token in hidden), response.text


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("overlap", [False, True], ids=["business-label", "overlapping-code"])
async def test_diagnosis_keeps_the_checked_object(iso_env, daily_objects, monkeypatch, overlap):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _reader(monkeypatch, label)
    if overlap:
        # In another source both the spoken name and the local code can denote a different member.
        entity = (await session.scalars(select(CanonicalEntity).filter_by(key="location"))).one()
        first, other = entity.members
        entity.members = [{**other, "source_codes": {
            **other["source_codes"], "partner": "L_A", "archive": "1050" + label,
        }}, first]
        await session.commit()
        with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
            db.execute("INSERT INTO facts VALUES ('2026-12-21', 'L_B', 30, 1, 100)")
            db.execute("UPDATE facts SET biz_day='2026-12-22 18:20:30' WHERE location='L_A' AND amount=80")
    turn = await ask(f"1050{label}12月22日的{metric}是多少？")
    observed = await _snapshot(session, turn)
    assert observed["rows"] == [[expected]] and "L_A" in observed["sql"] and "L_B" not in observed["sql"]
    scope = observed[meaning.OPTION]
    assert scope["metric_filters"] == {"site": "1050" + label}
    base = "/api/chat/turns/" + turn["id"]
    async with aclosing(await auth_env.login("reader")) as reader:
        context = await reader.get(base + "/attribution-context")
        _business_only(context)
        details = context.json()
        assert details["candidate_metric"]["key"] == scope["metric_key"]
        assert "1050" + label in details["detected_scope_label"]
        assert details["comparison"] == dict(base_period="2026-12-21", target_period="2026-12-22", grain="day", reason="")
        params = dict(metric_key=scope["metric_key"], base_period="2026-12-21", target_period="2026-12-22",
                      use_turn_scope=True)
        for override in ({"use_turn_scope": False}, {"filters": {}}, {"filters": {"site": "1051" + label}},
                         {"filters": {"site": "L_B"}}, {"base_period": "2026-12-20"}):
            refused = await reader.post(base + "/attribute", json={**params, **override})
            assert refused.status_code == 422, refused.text
        result = await reader.post(base + "/attribute", json=params)
        _business_only(result)
        tree = result.json()["attribution_tree"]
        assert tree, result.text
        assert tree["metric_key"] == scope["metric_key"]
        assert tree["base_period"] == params["base_period"] and tree["target_period"] == params["target_period"]
        gate = tree["stages"]["l0_gate"]
        before = 1 if label == "网点" else 92
        assert (gate["base_value"], gate["target_value"], gate["delta"]) == (before, expected, expected - before)
        assert tree["scope_filters"] == scope["metric_filters"]
        refreshed = await reader.get(base + "/attribution-context")
        _business_only(refreshed)
        assert refreshed.json()["attribution_trees"] == [tree]
        if overlap:
            original = result.json()["attribution_run_id"]
            repeated = await reader.post("/api/monitoring/checks/" + original + "/reevaluate", json={})
            _business_only(repeated)
            report = repeated.json()
            assert report["diagnosis_run_id"] != original and report["scope"] == scope["metric_filters"]
            assert (report["base_value"], report["target_value"], report["delta"]) == (before, expected, expected - before)
            entity.members = [other, {**first, "source_codes": {"daily_reports": "replacement"}}]
            await session.commit()
            existing = set(await session.scalars(select(Run.id)))
            stale = await reader.post("/api/monitoring/checks/" + original + "/reevaluate", json={})
            assert stale.status_code == 404 and "筛选对象已变化" in stale.text
            assert set(await session.scalars(select(Run.id))) == existing
    run_id = result.json()["attribution_run_id"]
    run = await session.get(Run, run_id)
    assert run.status == "succeeded" and run.started_by == "reader"
    shots = [load(k) for k in await session.scalars(select(Artifact.id).filter_by(run_id=run_id, kind="query_snapshot"))]
    assert any("L_A" in shot["sql"] and "L_B" not in shot["sql"] for shot in shots)


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
async def test_long_operating_history_does_not_truncate_the_question_period(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _reader(monkeypatch, label)
    with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
        db.executemany("INSERT INTO facts VALUES (?, 'L_A', 101, 1, 100)", [
            ((date(2024, 1, 1) + timedelta(days=i)).isoformat(),) for i in range(400)
        ])
    turn = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(session, turn))["rows"] == [[expected]]
    async with aclosing(await auth_env.login("reader")) as reader:
        result = await reader.post("/api/chat/turns/" + turn["id"] + "/attribute", json={})
        _business_only(result)
        tree = result.json()["attribution_tree"]
        gate = tree["stages"]["l0_gate"]
        assert (gate["base_period"], gate["target_period"]) == ("2026-12-21", "2026-12-22")
        assert (gate["base_value"], gate["target_value"], gate["delta"]) == (92, 152, 60)


@pytest.mark.skipif(not os.getenv("AGENTLAB_MODELING_DIST"), reason="requires built frontend and local Chrome")
@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_reader_opens_existing_answer_and_runs_bound_comparison(iso_env, daily_objects, monkeypatch):
    session, _, tmp = iso_env
    ask, label, metric, expected = daily_objects
    _reader(monkeypatch, label)
    turn = await ask(f"1050{label}12月22日的{metric}是多少？")
    assert (await _snapshot(session, turn))["rows"] == [[expected]]
    cid = await session.scalar(select(ConversationTurn.conversation_id).filter_by(id=turn["id"]))
    out = Path(os.getenv("AGENTLAB_MODELING_OUT", tmp)) / "question-attribution" / label
    out.mkdir(parents=True, exist_ok=True)
    async with aclosing(await auth_env.login("reader")) as reader:
        monkeypatch.setenv("AGENTLAB_READER_COOKIES", json.dumps(dict(reader.cookies)))
        try:
            await _run_browser(out, cid, json.dumps(dict(turn=turn["id"], label=label, metric=metric)),
                               script="check-question-attribution.mjs")
        finally:
            await platform_jobs.shutdown()
        result = await reader.get("/api/chat/turns/" + turn["id"] + "/attribution-context")
        _business_only(result)
        tree, = result.json()["attribution_trees"]
        gate = tree["stages"]["l0_gate"]
        assert gate["base_value"] == (1 if label == "网点" else 92) and gate["target_value"] == expected
