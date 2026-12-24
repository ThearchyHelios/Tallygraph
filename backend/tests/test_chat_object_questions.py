"""Short dates and numeric business objects must stay separate through query execution."""
from contextlib import closing
from datetime import datetime
import os
import sqlite3
import time
from types import SimpleNamespace

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import job, meaning
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from app.db.models_apps import App, AppGrant, AppVersion
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fixtures.sources import sqlite_source
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.watch_browser_provider import configure_watch_provider

SCENES = [
    ("工厂", "TEEP", "teep", "100.0 * SUM(amount) / SUM(available)", "%", 76),
    ("门店", "实收金额", "实收金额", "SUM(amount)", "元", 152),
    ("网点", "签收件数", "签收件数", "COUNT(*)", "件", 2),
]


@pytest.fixture
async def daily_objects(iso_env, request, monkeypatch):
    session, client, tmp = iso_env
    label, metric, term, expression, unit, expected = request.param
    db_path = tmp / "daily.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE facts (biz_day TEXT, location TEXT, amount INT, valid INT, available INT)")
        db.executemany("INSERT INTO facts VALUES (?, ?, ?, ?, 100)", [
            ("2026-12-22", "L_A", 72, 1), ("2026-12-22", "L_A", 80, 1),
            ("2026-12-22", "L_B", 97, 1), ("2026-12-22", "L_A", 66, 0),
            ("2026-12-21", "L_A", 92, 1), ("2026-12-23", "L_A", 83, 1),
            ("2025-12-22", "L_A", 88, 1),
        ])
    sid = await sqlite_source("daily_reports", db_path, schema=True)
    created = await client.post("/api/ontology/entities", json={
        "key": "location", "label": label,
        "bindings": [dict(source_id=sid, source_name="daily_reports", table_name="facts",
                          column_name="location", status="confirmed")],
        "members": [dict(value=code, label=code + label, aliases=["高新城"] if code == "1050" else ["新城"],
                         source_codes={"daily_reports": physical})
                    for code, physical in [("1050", "L_A"), ("1051", "L_B")]],
    })
    assert created.status_code == 201, created.text
    result = await client.post("/api/semantic-metrics", json={
        "key": "reported_value", "name": metric, "unit": unit, "source_id": sid,
        "table_name": "facts", "date_column": "biz_day", "sql_expression": expression,
        "filter_sql": "valid = 1", "status": "enabled",
        "dimensions": [dict(key="site", label=label, column="location", entity_key="location")],
    })
    assert result.status_code == 201, result.text
    app = App(name="经营日报", published_version=1)
    session.add(app)
    await session.flush()
    session.add(AppVersion(app_id=app.id, version=1, spec={}, spec_hash="daily", pins=[],
                           bindings={"slots": {"main": {"source_id": sid}}}))
    session.add(AppGrant(app_id=app.id, principal_kind="user", principal="reader", role="use"))
    await session.commit()

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="按数据回答。")
        # No dates or filters from the model. Both must come from the original question.
        return AIMessage(content="", tool_calls=[
            dict(name="metric_query", id="check", args=dict(metric="reported_value")),
        ])

    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    else:
        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    await run_manager.setup()
    try:
        async with _team(session, "daily_readers") as (reader, *_):
            cid = None

            async def ask(question, *, as_of="2026-12-24", follow=False, mode="auto"):
                nonlocal cid
                now = datetime.fromisoformat(as_of + "T12:00:00+08:00").timestamp()
                monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
                if not follow:
                    conversation = await reader.post("/api/conversations", json=dict(kind="chat", title=metric))
                    assert conversation.is_success, conversation.text
                    cid = conversation.json()["id"]
                assert cid is not None
                if mode == "auto":
                    return await _ask(reader, cid, [sid], question)
                from tests.test_chat_turns import _ask as start_turn, _done

                assert mode in ("fast", "deep")
                tid = await start_turn(reader, cid, question, datasource_ids=[sid], depth=mode, auto_route=False)
                assert (await _done(tid)).status == "succeeded"
                response = await reader.get(f"/api/chat/turns/{tid}")
                assert response.status_code == 200, response.text
                turn = response.json()["turn"]
                assert turn["question"] == question and turn["status"] == "done", turn["error"]
                return turn
            yield ask, label, term, expected
    finally:
        await job.shutdown()
        await run_manager.shutdown()


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("template", ["1050 12月22的{}是多少？", "1050{label} 12月22的{}是多少？",
                                      "1050{label} 2026年12月22日的{}是多少？"],
                         ids=["code", "name", "full-date"])
async def test_object_and_date_are_both_applied(iso_env, daily_objects, template):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    turn = await ask(template.format(term, label=label))
    await _assert_result(session, turn, term, expected, year=2026)


@pytest.mark.parametrize("daily_objects", [SCENES[0]], indirect=True, ids=["production"])
async def test_short_date_across_new_year_displays_the_resolved_year(iso_env, daily_objects):
    session, _, _ = iso_env
    ask, *_ = daily_objects
    turn = await ask("1050工厂 12月22日的teep是多少？", as_of="2026-01-03")
    await _assert_result(session, turn, "teep", 88, year=2025)


async def _assert_result(session, turn, term, expected, *, year):
    assert turn["run_id"] and turn["meta"].get("queries") == 1 and turn["meta"].get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert turn["meta"].get("objectInterpretation") == "verified", turn["answer"]
        assert turn["meta"]["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    day = f"{year}-12-22"
    public = turn["meta"]["questionScope"]
    assert public["start"] == public["end"] == day and public["grain"] == "total"
    assert public["metric_name"].casefold() == term and "metric_filters" not in public
    assert "1050" in turn["answer"] and day in turn["answer"]
    assert f"{expected}{public['unit']}" in turn["answer"].replace(" ", ""), turn["answer"]
    assert "L_A" not in turn["answer"]
    shot = (await session.scalars(select(Artifact.id).where(
        Artifact.run_id == turn["run_id"], Artifact.kind == "query_snapshot"))).one()
    snapshot = load(shot)
    assert snapshot["rows"] == [[expected]]
    assert list(snapshot[meaning.OPTION]["metric_filters"]) == ["site"]
    assert day in snapshot["sql"] and f"{year}-12-23" in snapshot["sql"]
    assert "L_A" in snapshot["sql"] and "L_B" not in snapshot["sql"]


@pytest.mark.parametrize("daily_objects", [SCENES[0]], indirect=True, ids=["production"])
@pytest.mark.parametrize("question", ["21050工厂 12月22的teep是多少？", "1050工厂 12月22的teep是多少？仅看华东"])
async def test_unknown_object_cannot_fall_back_to_a_broader_result(daily_objects, question):
    ask, *_ = daily_objects
    await _assert_asked(await ask(question))
