"""The evaluation runner and a reader must see the same metric, dates, scope and evidence."""
import os

import pytest
from sqlalchemy import select

from app.chat import intent, meaning
from app.core.artifact_store import load, put_json
from app.data import catalog, catalog_view
from app.eval.variants import view_of
from app.db.models import Artifact, Run
from app.db.models_metrics import SemanticMetric
from app.eval.answer import Driver, TurnContext
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_ledger_nlchange import _acting
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["manufacturing", "payments", "parcels"])
@pytest.mark.parametrize("depth", ["fast", "deep"])
async def test_evaluation_uses_same_business_question_and_authorized_receipt(iso_env, daily_objects, depth, monkeypatch):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    sid = await session.scalar(select(SemanticMetric.source_id).filter_by(key="reported_value"))
    await catalog.write_entry(session, sid, "facts", {
        "label": catalog.make_item("后来修改的目录说明", "human", "confirmed"),
        "business_date": catalog.make_item({"column": "biz_day", "rule": "后来改动的日期"}, "human", "confirmed"),
    }, if_version=0, actor="editor")
    await session.commit()
    notes = {"label": catalog.make_item("开评时保存的目录说明", "human", "confirmed"),
             "business_date": catalog.make_item({"column": "biz_day", "rule": "开评时保存的日期"}, "human", "confirmed")}
    snapshot = await put_json({"sources": {sid: {"tables": {"facts": {"version": 1, "notes": notes}}}}},
                              kind=catalog_view.SNAPSHOT_KIND)
    view = view_of({"catalog": {"mode": "reviewed" if depth == "deep" else "off"}}, snapshot)
    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        async def read(*args, **kwargs):
            return intent.Reading(kind="lookup", date_text="2026年12月22日",
                                  filters=[dict(dimension=label, value="1050")]), {}

        monkeypatch.setattr(intent, "read", read)
    question = f"劳驾，帮我瞧瞧1050{label}2026年12月22日的{term}，到底是多少呀？"
    actual = await ask(question, mode=depth)
    assert actual["run_id"] and actual["meta"]["queries"] == 1, actual["answer"]
    ctx = TurnContext(suite_id="", suite_name="日常提问", eval_run_id="", case_id=None,
                      case_seq=1, actor="reader", depth=depth, history=[], view=view,
                      assistant={"provider": "watch-assistant", "model": os.getenv("AGENTLAB_WATCH_LIVE_MODEL")})
    with _acting("reader"):
        driver = Driver(question, datasource_ids=[sid], ctx=ctx)
        turn = await driver.drive()
    assert turn.path == "ran" and turn.run_id, (turn.path, turn.reason, turn.asked)
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        usage = turn.usage["assistant"]
        assert usage["output_tokens"] and any(model in entry for entry in usage["by_model"])
    assert driver.catalog_view() == view
    chat_graph = (await session.get(Run, actual["run_id"])).graph
    eval_graph = (await session.get(Run, turn.run_id)).graph
    assert "后来修改的目录说明" in str(chat_graph)
    assert "后来修改的目录说明" not in str(eval_graph)
    assert ("开评时保存的目录说明" in str(eval_graph)) == (depth == "deep")
    snapshots = []
    for run_id in (actual["run_id"], turn.run_id):
        run = await session.get(Run, run_id)
        assert run.started_by == "reader" and run.status == "succeeded"
        assert run.options[meaning.OPTION] == driver.question_scope
        shot = (await session.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).one()
        snapshots.append(load(shot))
    for snap in snapshots:
        assert snap["rows"] == [[expected]] and not snap["truncated"]
        assert "2026-12-22" in snap["sql"] and "2026-12-23" in snap["sql"]
        assert "L_A" in snap["sql"] and "L_B" not in snap["sql"] and "valid" in snap["sql"]
    assert snapshots[0][meaning.OPTION] == snapshots[1][meaning.OPTION]
