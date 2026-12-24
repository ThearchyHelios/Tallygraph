"""The natural language reader may recommend a route but cannot grant access or edit operands."""
from datetime import date
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.chat import intent
from app.chat.clarification import Subject
from app.chat.period import resolve_period


def test_quoted_analysis_upgrades_only_auto():
    question = "这批客户的续费情况和折扣之间有没有联系"
    reading = intent.parse_reading(AIMessage(content=json.dumps(
        {"kind": "correlation", "cue": "有没有联系", "metrics": ["隐藏指标"], "date_text": "昨天"}
    )), question, [])
    assert reading.metrics == [] and not reading.date_text
    assert intent.route(reading, "fast", automatic=True)[0] == "deep"
    for depth in ("fast", "deep"):
        assert intent.route(reading, depth, automatic=False) == (depth, None)
    reading.cue = ""
    assert intent.route(reading, "fast", automatic=True)[0] == "fast"


@pytest.mark.parametrize("raw", [
    '{"kind":"lookup","sql":"x"}', '{"kind":"lookup","kind":"trend"}', '{"kind":"execute"}',
    '{"kind":"lookup","filters":[{"dimension":"门店","value":1}]}',
])
def test_model_does_not_supply_code_or_typed_tool_arguments(raw):
    with pytest.raises((ValidationError, ValueError)):
        intent.parse_reading(AIMessage(content=raw), "门店呢", [])


def test_only_authorized_business_vocabulary_is_exposed():
    dims = [dict(key="site", column="secret", label="网点"),
            dict(key="extra", label="仅归因", contribution_only=True)]
    metric = SimpleNamespace(dimensions=dims, sql_expression="hidden")
    entries = [SimpleNamespace(metric=metric, name=f"签收量{i}", aliases=["交付件数"]) for i in range(50)]
    subset = intent.catalog_for(entries, "签收量49")
    assert len(subset) == 40
    assert subset[0] == {"名称": "签收量49", "别名": ["交付件数"], "维度": ["网点"]}


@pytest.mark.parametrize("value", ["150", "22", "015", "06"])
def test_object_must_come_from_its_own_word_and_not_a_date(value):
    day = date(2026, 12, 24)
    question = "00150门店 12月22日实收金额"
    reading = intent.Reading(kind="lookup", date_text="12月22日", filters=[dict(dimension="门店", value=value)])
    subject = Subject(question, resolve_period(question, day))
    metric = SimpleNamespace(dimensions=[dict(label="门店", key="site")])
    assert intent.object_values(reading, subject, metric) == ()


def test_only_the_name_itself_can_cancel_a_provisional_deep_route():
    reading = intent.Reading(kind="lookup", metrics=["销售预测准确率"])
    question = "门店昨天的销售预测准确率是多少"
    assert intent.route(reading, "deep", automatic=True, question=question) == ("fast", None)
    assert intent.route(reading, "deep", automatic=True, question=question + "为什么下降") == ("deep", None)
    assert intent.route(reading, "deep", automatic=False, question=question) == ("deep", None)


def test_only_internal_readings_can_add_analysis_instructions():
    from app.api.copilot import GenerateIn
    from app.chat.job import ChatDriver

    request = GenerateIn.model_validate({"instruction": "本月的退货率", "_analysis_kind": "decision"})
    assert not request._analysis_kind
    driver = ChatDriver(SimpleNamespace(conversation_id="a", turn_id="b", request={}, on_phase=None),
                        question="哪种分货办法划算", datasource_ids=["visible"])
    driver.reading = intent.Reading(kind="decision", cue="划算", metrics=["模型输出不能写进指令"])
    actual = driver.generate_in(driver.question, None)
    assert actual._analysis_kind == "decision" and "决策分析" in actual.instruction
    assert "模型输出" not in actual.instruction and "_analysis_kind" not in actual.model_dump()


def test_only_the_complete_confirmed_set_can_request_scheduled_reads():
    from app.chat import meaning
    from app.engine.runner import RUN_OPTIONS_KEY
    from app.semantics.execution import BINDINGS

    a = dict(metric_id="one", metric_key="paid", metric_version=2, metric_filters={"branch": "010"})
    b = dict(metric_id="two", metric_key="received", metric_version=7, metric_filters={"location": "010"})
    scope = dict(metrics=[a, b], start="2026-12-22", end="2026-12-22", grain="total")
    options = {meaning.OPTION: scope, "metric_question": "010门店12月22日付款和收款分别是多少"}
    run = SimpleNamespace(extra={RUN_OPTIONS_KEY: options})
    assert not meaning.metric_calls(run)
    options[BINDINGS] = {"paid": a}
    assert not meaning.metric_calls(run)
    options[BINDINGS]["received"] = {**b, "metric_version": 6}
    assert not meaning.metric_calls(run)
    options[BINDINGS]["received"] = b
    first, second = meaning.metric_calls(run)
    assert first["args"]["filters"] == {"branch": "010"}
    assert second["args"]["filters"] == {"location": "010"}
    assert first["id"] != second["id"]
