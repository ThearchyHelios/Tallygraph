"""A reader asking for two measures of one object must receive two scoped results."""
from datetime import date
import os

from langchain_core.messages import AIMessage, ToolMessage
import pytest
from sqlalchemy import select

from app.chat import clarification, intent, meaning, metric_set
from app.core.artifact_store import load
from app.db.models import Artifact, RunEvent
from app.db.models_metrics import SemanticMetric
from app.providers import mock_model
from tests.fakes import auth_env
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_object_codes import _register, reports  # noqa: F401
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def _add_measure(session, monkeypatch, key, **fields):
    first = await session.scalar(select(SemanticMetric).filter_by(key=key))
    editor = await auth_env.login("editor")
    try:
        created = await editor.post("/api/semantic-metrics", json=dict(
            key="companion", source_id=first.source_id, table_name=first.table_name, date_column=first.date_column,
            status="enabled", **fields,
        ))
        assert created.status_code == 201, created.text
    finally:
        await editor.aclose()

    def decide(self, messages):
        if any(isinstance(m, ToolMessage) for m in messages):
            return AIMessage(content="按查询结果回答。")
        # Only request the measures. The server has to bind each local dimension.
        return AIMessage(content="", tool_calls=[
            dict(name="metric_query", id=k, args=dict(metric=k)) for k in (key, "companion")
        ])

    if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        monkeypatch.setattr(mock_model.MockChatModel, "_decide", decide)


async def _companion(session, label, monkeypatch, *, supported=True):
    name, expression, unit, result = {
        "工厂": ("有效工时", "SUM(amount)", "小时", 152),
        "门店": ("成交笔数", "COUNT(*)", "笔", 2),
        "网点": ("包裹重量", "SUM(amount)", "千克", 152),
    }[label]
    # The same business entity has a different dimension key in the second definition.
    dimension = dict(key="area", label=label, column="location", entity_key="location")
    await _add_measure(session, monkeypatch, "reported_value", name=name, unit=unit, sql_expression=expression,
                       filter_sql="valid = 1", dimensions=[dimension] if supported else [])
    return name, unit, result


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True, ids=["production", "retail", "logistics"])
@pytest.mark.parametrize("daily", [False, True], ids=["one-day", "trend"])
async def test_reader_asks_for_two_measures_of_one_object(iso_env, daily_objects, monkeypatch, daily):
    session, _, _ = iso_env
    ask, label, first, expected = daily_objects
    other, unit, value = await _companion(session, label, monkeypatch)
    period = "12月21日至12月22日按天" if daily else "12月22"
    turn = await ask(f"1050{label} {period}的{first}和{other}分别是多少？")
    meta = turn["meta"]
    assert turn["run_id"] and meta.get("queries") == 2 and meta.get("evidence"), turn["answer"]
    if model := os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
        assert meta["intent"]["kind"] == ("trend" if daily else "lookup")
        assert meta["usage"]["copilot"]["output_tokens"] > 0
        calls = await session.scalars(select(RunEvent.data).filter_by(run_id=turn["run_id"], type="llm.end"))
        assert any(model in c.get("model", "") and c.get("output_tokens", 0) > 0 for c in calls)
    public = meta["questionScope"]
    # The source registers the entire business label as the name of this member.
    assert public["objects"] == [f"1050{label}"]
    assert [m["metric_name"].casefold() for m in public["metrics"]] == [first, other]
    assert "metric_filters" not in str(public) and "L_A" not in turn["answer"]
    assert turn["answer"].count(label) >= 2 and turn["answer"].count("1050") >= 2
    assert f"{expected}{public['metrics'][0]['unit']}" in turn["answer"].replace(" ", "")
    assert f"{value}{unit}" in turn["answer"].replace(" ", "")
    artifacts = await session.scalars(select(Artifact.id).filter_by(run_id=turn["run_id"], kind="query_snapshot"))
    remaining = {"reported_value": ("site", expected), "companion": ("area", value)}
    for artifact in artifacts:
        snap = load(artifact)
        actual = snap[meaning.OPTION]
        dimension, result = remaining.pop(actual["metric_key"])
        assert actual["metric_filters"] == {dimension: f"1050{label}"}
        start = "2026-12-21" if daily else "2026-12-22"
        assert actual["start"] == start and actual["end"] == "2026-12-22"
        assert actual["grain"] == ("day" if daily else "total")
        assert "L_A" in snap["sql"] and "L_B" not in snap["sql"]
        assert start in snap["sql"] and "2026-12-23" in snap["sql"]
        if daily:
            prior = 1 if result == 2 else 92
            assert snap["rows"] == [[start, prior], ["2026-12-22", result]]
            assert f"{prior}{actual['unit']}" in turn["answer"].replace(" ", "")
        else:
            assert snap["rows"] == [[result]]
    assert not remaining


@pytest.mark.parametrize("reports", ["multiple", "named"], indirect=True)
async def test_reader_can_choose_a_shared_type_or_give_a_literal_name(iso_env, reports, monkeypatch):
    session, _, _ = iso_env
    first = await session.scalar(select(SemanticMetric).filter_by(key="effectiveness"))
    dims = [dict(key="location", label="工厂", column="plant_code")]
    multiple = len(first.dimensions) == 2
    if multiple:
        dims.append(dict(key="workline", label="产线", column="line_code"))
    await _add_measure(session, monkeypatch, "effectiveness", name="有效工时", unit="小时",
                       sql_expression="SUM(used)", dimensions=dims)
    if multiple:
        first_turn = await reports("1050 12月22的teep和有效工时分别是多少？", verbatim=True)
        await _assert_asked(first_turn)
        assert first_turn["meta"]["asked"]["options"] == ["工厂", "产线"]
        turn = await reports("产线", reply=True)
        assert turn["meta"]["questionScope"]["objects"] == ["产线 1050"]
        expected = ("97%", "97小时")
    else:
        if not os.getenv("AGENTLAB_WATCH_LIVE_MODEL"):
            async def read(*args, **kwargs):
                return intent.Reading(kind="lookup", metrics=["TEEP", "有效工时"], date_text="12月22",
                                      filters=[dict(dimension="工厂", value="青山")]), {}
            monkeypatch.setattr(intent, "read", read)
        turn = await reports("麻烦你帮我看下青山工厂 12月22的teep和有效工时分别是多少？", verbatim=True)
        assert turn["meta"]["questionScope"]["objects"] == ["工厂 青山"]
        expected = ("76%", "152小时")
    assert turn["run_id"] and turn["meta"]["queries"] == 2 and turn["meta"]["evidence"]
    assert all(value in turn["answer"].replace(" ", "") for value in expected)


@pytest.mark.parametrize("daily_objects", [SCENES[1]], indirect=True, ids=["retail"])
@pytest.mark.parametrize("case", ["missing", "partial", "negated", "unknown", "conflict"])
async def test_reader_never_receives_a_wider_or_different_group(iso_env, daily_objects, monkeypatch, case):
    ask, label, first, _ = daily_objects
    other, *_ = await _companion(iso_env[0], label, monkeypatch, supported=case != "missing")
    question = {
        "missing": f"1050门店 12月22的{first}和{other}分别是多少？",
        "partial": f"12月22日的{first}，1050门店的{other}分别是多少？",
        "negated": f"不含1050门店 12月22的{first}和{other}分别是多少？",
        "unknown": f"1050门店 12月22的{first}和{other}分别是多少？仅看华东",
        "conflict": f"1050门店的{first}、1051门店的{other}在12月22日分别是多少？",
    }[case]
    await _assert_asked(await ask(question))


@pytest.mark.parametrize("case", ["plain", "ambiguous", "conflict", "dropped"])
async def test_physical_dimensions_need_a_shared_identity_and_keep_code_case(iso_env, case):
    session, client, _ = iso_env
    sid = await _register(iso_env, "multiple" if case == "ambiguous" else "plain")
    dimensions = [dict(key="location", label="工厂", column="line_code" if case == "conflict" else "plant_code")]
    if case == "ambiguous":
        dimensions.append(dict(key="line", label="产线", column="line_code"))
    result = await client.post("/api/semantic-metrics", json=dict(
        key="total", name="有效工时", unit="小时", source_id=sid, table_name="output", date_column="day",
        sql_expression="SUM(used)", status="enabled", dimensions=dimensions,
    ))
    assert result.status_code == 201, result.text
    code = "1050" if case == "ambiguous" else "AB-1050工厂"
    question = f"{code} 2026年12月22日的TEEP和有效工时分别是多少？"
    if case == "dropped":
        question += "仅看华东"
    subject = clarification.Subject(question, meaning.question_period(question, date(2026, 12, 24)))
    reading = intent.Reading(kind="lookup", metrics=["TEEP", "有效工时"],
                             date_text="2026年12月22日" if case != "dropped" else "仅看华东",
                             filters=[] if case == "ambiguous" else [dict(dimension="工厂", value="AB-1050")])
    pending, scope, issue = await metric_set.resolve(session, subject, [sid], None, reading=reading)
    if case in ("conflict", "dropped"):
        assert issue and not scope
        return
    if case == "ambiguous":
        assert issue and not scope and pending.options == ("工厂", "产线")
        amended = clarification.reply(pending.dump(), "工厂", date(2026, 12, 24))
        assert amended and amended.members == pending.members
        _, scope, issue = await metric_set.resolve(session, amended, [sid], None)
    else:
        assert pending.object_values == (("工厂", "AB-1050"),)
    assert not issue, issue
    value = "1050" if case == "ambiguous" else "AB-1050"
    assert [m["metric_filters"] for m in scope["metrics"]] == [{"plant": value}, {"location": value}]
