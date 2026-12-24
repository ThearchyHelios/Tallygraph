"""A reader's selected mode, query evidence and access to definitions must agree."""
import os
import re

import pytest
from sqlalchemy import select

from app.chat import intent, meaning
from app.core.artifact_store import load
from app.data import catalog
from app.db.models import Artifact, Run, RunEvent
from app.db.models_metrics import SemanticMetric
from app.db.models_plans import PlanRun
from tests.fakes import auth_env
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_definition_maintenance import _catalog
from tests.test_modeling_onboarding import iso_env  # noqa: F401


pytestmark = [
    pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"]),
    pytest.mark.parametrize("mode", ["auto", "fast", "deep"]),
]
DISPLAY = {label: (name, unit) for label, name, _, _, unit, _ in SCENES}


@pytest.fixture(autouse=True)
def local_reader(daily_objects, monkeypatch):
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        return
    _, label, term, _ = daily_objects
    name, _ = DISPLAY[label]

    async def read(question, sources, day, *, context=None):
        if "对账" in question or "总计" in question:
            return intent.Reading(kind="lookup", metrics=[name + "对账值" if "对账" in question else name],
                                  date_text="12月22日" if "对账" in question else "",
                                  filters=[dict(dimension=label, value="1050")]), {}
        if "高新城" in question:
            return intent.Reading(kind="diagnose", metrics=[name], cue="为什么少了", date_text="12月22日"), {}
        if "怎么算" in question:
            return intent.Reading(kind="definition", metrics=[name], metric_text=term, cue="怎么算"), {}
        return intent.Reading(kind="diagnose", metrics=[name], metric_text=term, cue="咋就少了这么多",
                              date_text="12月22日", filters=[dict(dimension=label, value="1050")]), {}

    monkeypatch.setattr(intent, "read", read)


def _intent(turn, kind, depth):
    meta = turn["meta"]
    assert meta["intent"]["kind"] == kind and meta["depth"] == depth, meta
    if os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["usage"]["copilot"]["output_tokens"] > 0
    assert not meta.get("asked"), turn["answer"]
    assert not meta.get("attribution_trees")
    assert not any(term in turn["answer"] for term in (
        "reported_value", "biz_day", "daily_reports", "location", "valid =", "L_A", "L_B",
    ))
    return meta


async def test_colloquial_diagnosis_checks_the_requested_metric_before_explaining(iso_env, daily_objects, mode):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    name, unit = DISPLAY[label]
    turn = await ask(f"1050{label}12月22日的{term}咋就少了这么多？", mode=mode)
    actual = "fast" if mode == "fast" else "deep"
    meta = _intent(turn, "diagnose", actual)
    assert bool(meta.get("auto_routed")) == (mode == "auto")
    assert turn["run_id"] and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
    run = await session.get(Run, turn["run_id"])
    assert run.started_by == "reader" and run.status == "succeeded"
    events = list((await session.scalars(select(RunEvent).filter_by(run_id=run.id).order_by(RunEvent.seq))).all())
    order = [e.type for e in events]
    assert any(e.data.get("code") == "confirmed_metrics" for e in events if e.type == "log")
    assert order.index("tool.start") < order.index("llm.end")
    assert len([e for e in events if e.type == "tool.start" and e.data.get("tool") == "metric_query"]) == 1
    assert run.origin["turn_id"] == turn["id"] and run.origin.get("depth", "deep") == actual
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=run.id, type="llm.end"))
        assert any(model in call.get("model", "") and call.get("output_tokens", 0) > 0 for call in calls)

    scope = meta["questionScope"]
    assert scope["start"] == scope["end"] == "2026-12-22" and scope["grain"] == "total"
    assert scope["metric_name"] == name and scope["unit"] == unit
    artifact = (await session.scalars(select(Artifact.id).filter_by(run_id=run.id, kind="query_snapshot"))).one()
    snapshot = load(artifact)
    assert not snapshot["truncated"] and snapshot["rows"] == [[expected]]
    assert snapshot[meaning.OPTION]["metric_key"] == "reported_value"
    assert list(snapshot[meaning.OPTION]["metric_filters"]) == ["site"]
    sql = snapshot["sql"]
    assert "2026-12-22" in sql and "2026-12-23" in sql and "valid" in sql
    assert "L_A" in sql and "L_B" not in sql
    answer = turn["answer"].replace(" ", "")
    assert all(item in answer for item in (label, "1050", name, "2026-12-22", f"{expected}{unit}")), answer
    # One day's value proves neither a decline nor its cause. No diagnosis runs without the user.
    assert not re.search(r"由于|主要原因是|导致了|下降了|降低了|减少了|下滑了|根因是", answer), answer
    assert await session.scalar(select(PlanRun.id)) is None


async def test_definition_question_uses_the_reader_visible_definition_without_a_data_query(iso_env, daily_objects, mode):
    session, _, _ = iso_env
    ask, label, term, _ = daily_objects
    name, unit = DISPLAY[label]
    # A ratio cannot be described by a single aggregate label. Seed the business
    # meaning separately from its expression, just as a definition owner would.
    description = {
        "工厂": "有效运转时长总和占可用时长总和的百分比",
        "门店": "已核销收款的金额合计",
        "网点": "有效签收单的件数",
    }[label]
    metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    metric.description = description
    await catalog.write_entry(session, metric.source_id, "facts", {
        "valid_filter": catalog.make_item("valid = 1", "human", "confirmed"),
        "business_date": catalog.make_item({"column": "biz_day", "rule": "业务发生日"}, "human", "confirmed"),
    }, if_version=0, actor="editor")
    await session.commit()
    turn = await ask(f"{term}这个指标是怎么算的？", mode=mode)
    meta = _intent(turn, "definition", "fast" if mode == "auto" else mode)
    assert not turn["run_id"] and not meta.get("queries") and not meta.get("questionScope")
    assert await session.scalar(select(Run.id)) is None
    assert await session.scalar(select(Artifact.id).filter_by(kind="query_snapshot")) is None
    assert name in turn["answer"] and unit in turn["answer"], turn["answer"]
    assert not re.search(r"\b(?:SELECT|WHERE)\b|\b(?:COUNT|SUM)\s*\(|\b(?:amount|available)\b", turn["answer"], re.I)
    # Compare with the same definition the ordinary reader can inspect in the directory.
    reader = await auth_env.login("reader")
    try:
        sid = meta["scope"][0]["id"]
        entry = (await _catalog(reader, sid))["metric"]
        detail = (await _catalog(reader, sid, [entry["ref"]]))["metric"]
    finally:
        await reader.aclose()
    assert detail["name"] == name and detail["unit"] == unit
    assert detail["definition"] == description and description in turn["answer"]
    assert detail["date_basis"] == "业务发生日" and detail["date_basis"] in turn["answer"]
    if label != "工厂":
        assert detail["calculation"] == ("求和" if label == "门店" else "统计记录数")
        assert detail["inclusion"] == "仅计入目录确认的有效记录"
    for key in ("calculation", "inclusion", "calendar", "grain"):
        if detail[key]:
            assert detail[key] in turn["answer"]

    for note in detail["notes"]:
        assert note in turn["answer"]


async def test_cause_question_cannot_shorten_a_registered_object(iso_env, daily_objects, mode):
    session, _, _ = iso_env
    ask, label, term, expected = daily_objects
    turn = await ask(f"高新城{label}12月22日的{term}为什么少了？", mode=mode)
    _intent(turn, "diagnose", "fast" if mode == "fast" else "deep")
    snap = load((await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert snap["rows"] == [[expected]] and "L_A" in snap["sql"] and "L_B" not in snap["sql"]


async def test_lookup_of_an_existing_reconciled_value_is_not_a_request_for_reconciliation(iso_env, daily_objects, mode):
    session, _, _ = iso_env
    ask, label, _, expected = daily_objects
    metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    name = metric.name + "对账值"
    metric.name = name
    await session.commit()
    turn = await ask(f"1050{label}12月22日的{name}是多少？", mode=mode)
    meta = _intent(turn, "lookup", "fast" if mode == "auto" else mode)
    assert not meta.get("route_reason") and not meta.get("auto_routed")
    assert meta["questionScope"]["metric_name"] == name
    snap = load((await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert snap["rows"] == [[expected]] and "L_A" in snap["sql"] and "L_B" not in snap["sql"]
    assert "2026-12-22" in snap["sql"]


async def test_total_on_an_undated_measure_still_requires_the_original_object(iso_env, daily_objects, mode):
    session, _, _ = iso_env
    ask, label, term, _ = daily_objects
    metric = await session.scalar(select(SemanticMetric).filter_by(key="reported_value"))
    metric.date_column = ""
    await session.commit()
    turn = await ask(f"1050{label}的{term}总计是多少？", mode=mode)
    meta = _intent(turn, "lookup", "fast" if mode == "auto" else mode)
    assert meta["questionScope"]["undated"] and meta["questionScope"]["grain"] == "total"
    snap = load((await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    expected = {"工厂": 83, "网点": 5, "门店": 415}[label]
    assert snap["rows"] == [[expected]]
    assert "L_A" in snap["sql"] and "L_B" not in snap["sql"] and "valid" in snap["sql"]
