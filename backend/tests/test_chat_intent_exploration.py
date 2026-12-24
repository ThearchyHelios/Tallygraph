"""Reader questions over confirmed source labels with no registered metric or workflow."""
from contextlib import closing
from datetime import datetime
import os
import sqlite3
import time
from types import SimpleNamespace

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import intent, job, meaning, object_interpretation
from app.core.artifact_store import load
from app.data import catalog
from app.db.base import new_id
from app.db.models import Artifact, Run, RunEvent
from app.db.models_apps import App, AppGrant, AppVersion
from app.db.models_metrics import SemanticMetric
from app.engine.runner import run_manager
from app.providers import mock_model
from tests.fixtures.sources import sqlite_source
from tests.test_chat_turns import _ask, _conversation, _done
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.watch_browser_provider import configure_watch_provider


async def _source(env, industry, label, unit):
    session, _, tmp = env
    path = tmp / "register.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE facts (biz_day TEXT, amount INTEGER, eligible INTEGER)")
        db.executemany("INSERT INTO facts VALUES (?, ?, ?)", [
            ("2025-12-22", 998, 1), ("2026-12-20", 822, 1), ("2026-12-21", 57, 1),
            ("2026-12-22", 32, 1), ("2026-12-22", 49, 1), ("2026-12-22", 762, 0),
            ("2026-12-23", 923, 1),
        ])
    sid = await sqlite_source(industry, path, schema=True)

    def note(v):
        return catalog.make_item(v, "human", "confirmed")

    await catalog.write_entry(session, sid, "facts", {
        "label": note(label + "明细"), "valid_filter": note("eligible = 1"),
        "business_date": note({"column": "biz_day", "rule": "按业务发生日统计"}),
        "columns": {"amount": {"label": note(label), "unit": note(unit)},
                    "eligible": {"label": note("是否有效")}},
    }, if_version=0, actor="editor")
    aid = new_id()
    session.add_all([
        App(id=aid, name="经营明细", published_version=1, created_by="editor"),
        AppVersion(app_id=aid, version=1, spec={}, spec_hash="daily", pins=[],
                   bindings={"slots": {"main": {"source_id": sid}}}),
        AppGrant(app_id=aid, principal_kind="user", principal="reader", role="use"),
    ])
    await session.commit()
    assert not await session.scalar(select(SemanticMetric.id).filter_by(source_id=sid))
    # PostgreSQL concurrent checkpoint indexes wait for every earlier snapshot.
    await session.commit()
    return sid


def _offline(monkeypatch, industry, daily):
    async def read(question, *, catalog, **kwargs):
        assert not catalog
        return intent.Reading(kind="trend" if daily else "lookup",
                              date_text="12月21日至22日" if daily else "12月22日",
                              grain_text="按天" if daily else ""), {}

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="根据结果回答。")
        start = "2026-12-21" if daily else "2026-12-22"
        sql = (f"SELECT {'date(biz_day) AS day, ' if daily else ''}SUM(amount) AS total "
               f"FROM facts WHERE eligible = 1 AND biz_day >= '{start}' AND biz_day < '2026-12-23'")
        if daily:
            sql += " GROUP BY date(biz_day) ORDER BY day"
        return AIMessage(content="", tool_calls=[dict(name="db_query__" + industry, id="sum", args=dict(sql=sql))])

    monkeypatch.setattr(object_interpretation, "interpret", read)
    monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)


@pytest.mark.parametrize(("industry", "label", "unit"), [
    ("retail", "实收金额", "元"), ("logistics", "签收件数", "件"), ("support", "结案工单数", "单"),
])
@pytest.mark.parametrize("daily", [False, True], ids=["explicit-fast", "auto-daily"])
async def test_reader_asks_from_source_labels_without_a_metric(iso_env, industry, label, unit, daily, monkeypatch):
    session, _, _ = iso_env
    sid = await _source(iso_env, industry, label, unit)
    now = datetime.fromisoformat("2026-12-24T12:00:00+08:00").timestamp()
    monkeypatch.setattr(job, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        await configure_watch_provider(session, model)
    else:
        _offline(monkeypatch, industry, daily)
    question = (f"12月21日至22日的{label}按天看，只看有效记录" if daily
                else f"12月22日{label}一共多少？只看有效记录")
    await run_manager.setup()
    try:
        async with _team(session, "register_readers") as (reader, _, _, editor, _):
            cid = await _conversation(reader, "核对" + label)
            tid = await _ask(reader, cid, question, depth="fast", auto_route=daily, datasource_ids=[sid])
            await _done(tid)
            turn = (await reader.get(f"/api/chat/turns/{tid}")).json()["turn"]
            assert turn["status"] == "done" and turn["run_id"], turn.get("answer") or turn.get("error")
            meta = turn["meta"]
            assert meta["intent"]["kind"] == ("trend" if daily else "lookup")
            assert meta["depth"] == "fast" and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
            if model:
                assert meta["usage"]["copilot"]["output_tokens"] > 0
                calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
                assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
            run = await session.get(Run, turn["run_id"])
            assert run.started_by == "reader" and run.status == "succeeded"
            scope = dict(start="2026-12-21" if daily else "2026-12-22", end="2026-12-22",
                         grain="day" if daily else "total")
            assert run.options[meaning.OPTION] == scope == meta["questionScope"]
            shot = (await session.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).one()
            snapshot = load(shot)
            assert snapshot[meaning.OPTION] == scope and snapshot["source"] == industry
            proof = snapshot["catalog_sum"]
            assert proof["label"] == label and proof["unit"] == unit and not snapshot["truncated"]
            # The SQL may use any supported date spelling, aliases and output order.
            rows = [[row[index] for index in proof["indices"]] for row in snapshot["rows"]]
            assert sorted(rows) == ([["2026-12-21", 57], ["2026-12-22", 81]] if daily else [[81]])
            answer = turn["answer"].replace(" ", "")
            assert label in answer and "2026-12-22" in answer and f"81{unit}" in answer
            if daily:
                assert "2026-12-21" in answer and f"57{unit}" in answer
            checked = await editor.get(f"/api/runs/{run.id}/verify")
            assert checked.status_code == 200 and checked.json()["ok"], checked.text
    finally:
        await job.shutdown()
        await run_manager.shutdown()
