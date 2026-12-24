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
