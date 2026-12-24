"""A business user needs all groups for the specified period, with labels and citable data."""
from contextlib import closing
from datetime import date
import os
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.chat import clarification, intent, intent_breakdown as breakdown, meaning, metric_choice
from app.core.artifact_store import load
from app.db.models import Artifact, DataSource, RunEvent
from tests.fakes import auth_env
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("interval", [False, True], ids=["single-day", "two-days"])
async def test_reader_gets_complete_dimension_breakdown(iso_env, daily_objects, interval):
    session, _, _ = iso_env
    ask, label, metric, result = daily_objects
    if interval:
        question = f"12月21日至12月22日各{label}的{metric}分别是多少？"
        result = {"工厂": 244 / 3, "门店": 244, "网点": 3}[label]
    else:
        question = f"帮我看下12月22日的{metric}，按{label}分组"
    turn = await ask(question)
    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 1 and meta.get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["intent"]["kind"] == meta["intent"]["resolved_kind"] == "breakdown"
        assert meta["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    scope = meta["questionScope"]
    assert scope["group_label"] == label and "metric_group" not in scope
    assert scope["grain"] == "total" and scope["metric_name"].casefold() == metric
    assert scope["start"] == ("2026-12-21" if interval else "2026-12-22")
    assert scope["end"] == "2026-12-22"
    shot = (await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(shot)
    assert snapshot[meaning.OPTION]["metric_group"] == "site"
    assert "GROUP BY" in snapshot["sql"] and "location" in snapshot["sql"]
    assert scope["start"] in snapshot["sql"] and "2026-12-23" in snapshot["sql"]
    assert "valid" in snapshot["sql"] and "LIMIT 101" in snapshot["sql"]
    expected = {f"1050{label}": result, f"1051{label}": 1 if label == "网点" else 97}
    assert not snapshot["truncated"] and snapshot["row_count"] == len(snapshot["rows"]) == 2
    assert dict(snapshot["rows"]) == pytest.approx(expected)
    assert all(item in turn["answer"] for item in expected), turn["answer"]
    for item, value in expected.items():
        line, = (line for line in turn["answer"].splitlines() if item in line)
        shown = f"{value:.2f}" if isinstance(value, float) else str(value)
        assert shown in line.split(item)[1] and scope["unit"] in line, line
    assert "L_A" not in str(snapshot) and "L_B" not in str(snapshot)
    assert all(code not in turn["answer"] for code in ("L_A", "L_B", "reported_value", "site"))
    origin = load(snapshot["group_origin"])
    assert dict(zip(origin["codes"], origin["labels"], strict=True)) == {"L_A": f"1050{label}", "L_B": f"1051{label}"}
    reader = await auth_env.login("reader")
    try:
        restricted = await reader.get(f"/api/artifacts/{shot}")
        assert restricted.status_code == 200 and restricted.json()["content"]["rows"] == snapshot["rows"]
        assert (await reader.get(f"/api/artifacts/{snapshot['group_origin']}")).status_code == 403
        assert (await reader.get(f"/api/runs/{turn['run_id']}/verify")).status_code == 403
    finally:
        await reader.aclose()
    editor = await auth_env.login("editor")
    try:
        verified = await editor.get(f"/api/runs/{turn['run_id']}/verify")
        assert verified.status_code == 200 and verified.json()["ok"], verified.text
    finally:
        await editor.aclose()


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
@pytest.mark.parametrize("extra", ["只看华东", "按天", "从高到低排序", "最高的三家", "按渠道分组"])
async def test_do_not_substitute_a_total_or_drop_a_second_condition(daily_objects, extra):
    ask, *_ = daily_objects
    await _assert_asked(await ask(f"12月22日的实收金额按门店分组，{extra}"))


@pytest.mark.parametrize("daily_objects", [SCENES[2]], indirect=True, ids=["logistics"])
@pytest.mark.parametrize("problem", ["unknown", "truncated", "masked"])
async def test_whole_group_set_must_be_supported_in_the_actual_results(iso_env, daily_objects, problem):
    session, _, tmp = iso_env
    ask, *_ = daily_objects
    if problem == "masked":
        source = await session.scalar(select(DataSource).filter_by(name="daily_reports"))
        source.options = {**(source.options or {}), "mask_columns": ["location"]}
        await session.commit()
    else:
        count = 101 if problem == "truncated" else 1
        with closing(sqlite3.connect(tmp / "daily.db")) as db, db:
            db.executemany("INSERT INTO facts VALUES ('2026-12-22', ?, 999, 1, 100)",
                           [(f"UNMAPPED_{i}",) for i in range(count)])
    turn = await ask("12月22日的签收件数按网点分组")
    assert all(t not in turn["answer"] for t in ("1050", "1051", "UNMAPPED", "L_A", "L_B"))
    if problem == "masked":
        await _assert_asked(turn)
        assert "权限" in turn["answer"]
        return
    assert turn["run_id"] and turn["meta"]["queries"] == 1
    assert ("分组结果不完整" if problem == "truncated" else "业务名称") in turn["answer"], turn["answer"]
    shot = (await session.scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one()
    snapshot = load(shot)
    assert snapshot["group_issue"] and not snapshot["rows"] and "UNMAPPED_" not in str(snapshot)
    assert snapshot["truncated"] == (problem == "truncated")


def test_complete_projection_or_no_values():
    scope = {"metric_group": "region", "metric_key": "served", "group_label": "大区"}
    detail = dict(columns=["region", "served"], rows=[["FO", 1], ["SO", 2]], row_count=2)
    labels = {"FO": "北区", "SO": "南区"}
    assert breakdown.project(detail, scope, labels) == ([["北区", 1], ["南区", 2]], "")
    assert breakdown.project(detail, scope, labels, masked=True)[0] == []
    assert breakdown.project({**detail, "truncated": True}, scope, labels)[0] == []
    for invalid in (None, {}, {"FO": "北区"}, {**labels, "SO": "北区"}, {**labels, "FO": "x|y"}):
        rows, issue = breakdown.project(detail, scope, invalid)
        assert not rows and issue
    many = [[f"分区{i}", i] for i in range(101)]
    assert breakdown.project({**detail, "rows": many[:-1], "row_count": 100}, scope, {}) == (many[:-1], "")
    rows, issue = breakdown.project({**detail, "rows": many, "row_count": 101}, scope, {})
    assert not rows and "不完整" in issue


@pytest.mark.parametrize("mode", ["sql_template", "contribution", "invented"])
async def test_group_cannot_be_invented_by_the_model_or_applied_to_an_unsupported_definition(mode):
    dim = dict(key="region", label="地区", column="territory", contribution_only=mode == "contribution")
    metric = SimpleNamespace(name="访问量", key="visits", aliases=[], dimensions=[dim], date_column="biz_day",
                             calc_mode="sql_template" if mode == "sql_template" else "expression")
    lookup = "12月22日访问量" + ("" if mode == "invented" else "按地区分组")
    choice = metric_choice.Choice(metric=metric)
    subject = clarification.Subject(lookup, meaning.question_period(lookup, date(2026, 12, 24)))
    _, scope, issue = await breakdown.resolve(None, subject, choice, intent.Reading(kind="breakdown", group="地区"))
    assert issue and not scope

@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
async def test_missed_group_keeps_an_auditable_reading_and_never_returns_one_total(
        iso_env, daily_objects, monkeypatch):
    ask, label, term, _ = daily_objects

    async def read(*args, **kwargs):
        return intent.Reading(kind="lookup", date_text="12月21日至12月22日"), {}

    monkeypatch.setattr(intent, "read", read)
    turn = await ask(f"12月21日至12月22日各{label}的{term}分别是多少？")
    assert turn["meta"]["intent"] == {"kind": "lookup", "resolved_kind": "breakdown"}
    assert turn["meta"]["questionScope"]["group_label"] == label
    snapshot = load((await iso_env[0].scalars(select(Artifact.id).filter_by(
        run_id=turn["run_id"], kind="query_snapshot"))).one())
    assert "GROUP BY" in snapshot["sql"] and len(snapshot["rows"]) == 2
    assert {row[0] for row in snapshot["rows"]} == {"1050" + label, "1051" + label}
