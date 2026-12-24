"""An object code must select exactly one authorized dimension in the current source."""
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
from app.db.base import new_id
from app.db.models import Artifact, RunEvent
from app.db.models_apps import App, AppGrant, AppVersion
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fixtures.sources import sqlite_source
from tests.test_chat_clarification import _ask, _assert_asked
from tests.test_chat_turns import _conversation
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.watch_browser_provider import configure_watch_provider


async def _register(iso_env, mode):
    session, client, tmp = iso_env
    db_path = tmp / "results.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TABLE output (day TEXT, plant_code TEXT, line_code TEXT, used INT, available INT)")
        db.executemany("INSERT INTO output VALUES (?, ?, ?, ?, 100)", [
            ("2026-12-22", "1050", "3001", 72), ("2026-12-22", "1050", "3002", 80),
            ("2026-12-22", "1051", "1050", 97), ("2026-12-23", "1050", "3001", 43),
        ])
    sid = await sqlite_source("operations", db_path, schema=True)
    plant = dict(key="plant", label="工厂", column="plant_code")
    if mode in ("mapped", "open"):
        # Another source uses 1050 for a different site. Its member appears first.
        members = [
            dict(value="NORTH", label="北区", source_codes={"operations": "1051", "partner": "1050"}),
            dict(value="SOUTH", label="南区", source_codes={"operations": "1050", "partner": "7050"}),
        ] if mode == "mapped" else []
        created = await client.post("/api/ontology/entities", json=dict(
            key="location", label="工厂", members=members,
            bindings=[dict(source_id=sid, source_name="operations", table_name="output",
                           column_name="plant_code", status="confirmed")],
        ))
        assert created.status_code == 201, created.text
        plant["entity_key"] = "location"
    if mode == "contribution":
        plant["contribution_only"] = True
    dims = [] if mode == "none" else [plant]
    if mode == "multiple":
        dims.append(dict(key="line", label="产线", column="line_code"))
    result = await client.post("/api/semantic-metrics", json=dict(
        key="effectiveness", name="TEEP", unit="%", source_id=sid, table_name="output", date_column="day",
        sql_expression="100.0 * SUM(used) / SUM(available)", status="enabled", dimensions=dims,
    ))
    assert result.status_code == 201, result.text
    aid = new_id()
    session.add_all([
        App(id=aid, name="运营日报", published_version=1),
        AppVersion(app_id=aid, version=1, spec={}, spec_hash="output", pins=[],
                   bindings={"slots": {"main": {"source_id": sid}}}),
        AppGrant(app_id=aid, principal_kind="user", principal="reader", role="use"),
    ])
    await session.commit()
    return sid


@pytest.fixture
async def reports(iso_env, request, monkeypatch):
    session, _, _ = iso_env
    sid = await _register(iso_env, request.param)
    now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="根据查询结果回答。")
        return AIMessage(content="", tool_calls=[
            dict(name="metric_query", id="read", args=dict(metric="effectiveness")),
        ])

    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    else:
        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)
    await run_manager.setup()
    try:
        async with _team(session, "report_readers") as (reader, *_):
            cid = None

            async def ask(subject, *, reply=False):
                nonlocal cid
                if not reply:
                    cid = await _conversation(reader, "运营核对")
                question = subject if reply else f"{subject} 12月22的teep是多少？"
                return await _ask(reader, cid, [sid], question)
            yield ask
    finally:
        await job.shutdown()
        await run_manager.shutdown()


async def _assert_selected(session, turn, dimension, expected):
    assert turn["run_id"] and turn["meta"].get("queries") == 1 and turn["meta"].get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    public = turn["meta"]["questionScope"]
    assert public["start"] == public["end"] == "2026-12-22" and public["grain"] == "total"
    assert "metric_filters" not in public and f"{expected}%" in turn["answer"].replace(" ", "")
    shot = (await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(shot)
    assert snapshot["rows"] == [[expected]]
    assert list(snapshot[meaning.OPTION]["metric_filters"]) == [dimension]
    assert dimension + "_code" in snapshot["sql"] and "1050" in snapshot["sql"]
    assert "1051" not in snapshot["sql"] and "7050" not in snapshot["sql"]


@pytest.mark.parametrize("reports", ["plain", "open", "mapped"], indirect=True)
@pytest.mark.parametrize("subject", ["1050", "1050工厂"], ids=["code", "qualified"])
async def test_filter_declared_dimension_by_local_code(iso_env, reports, subject):
    await _assert_selected(iso_env[0], await reports(subject), "plant", 76)


@pytest.mark.parametrize("reports", ["multiple"], indirect=True)
async def test_same_code_in_two_dimensions_requires_a_choice(reports):
    ambiguous = await reports("1050")
    await _assert_asked(ambiguous)
    guidance = [ambiguous["answer"], *ambiguous["meta"]["asked"]["options"]]
    assert all(any(label in text for text in guidance) for label in ("工厂", "产线")), guidance


@pytest.mark.parametrize("reports", ["multiple"], indirect=True)
@pytest.mark.parametrize("subject,dimension,expected", [("1050工厂", "plant", 76), ("1050产线", "line", 97)])
async def test_dimension_label_resolves_a_shared_code(iso_env, reports, subject, dimension, expected):
    await _assert_selected(iso_env[0], await reports(subject), dimension, expected)


@pytest.mark.parametrize("reports", ["mapped"], indirect=True)
async def test_another_source_cannot_supply_the_local_code(reports):
    await _assert_asked(await reports("7050工厂"))


@pytest.mark.parametrize("reports", ["none", "contribution"], indirect=True)
async def test_object_is_never_discarded_for_unfilterable_metrics(reports):
    for subject in ("1050", "1050工厂"):
        await _assert_asked(await reports(subject))


@pytest.mark.parametrize("reports", ["multiple"], indirect=True)
@pytest.mark.parametrize("reply,key,result", [("工厂", "plant", 76), ("第二个", "line", 97), ("1050工厂", "plant", 76)])
async def test_reply_keeps_the_object_code_date_and_metric(iso_env, reports, reply, key, result):
    first = await reports("1050")
    await _assert_asked(first)
    assert first["meta"]["asked"]["options"] == ["工厂", "产线"]
    await _assert_selected(iso_env[0], await reports(reply, reply=True), key, result)


@pytest.mark.parametrize("reports", ["multiple"], indirect=True)
async def test_dimension_without_a_value_cannot_run_a_total(reports):
    turn = await reports("工厂")
    await _assert_asked(turn)
    assert "工厂" in turn["answer"] and "TEEP" in turn["answer"]
