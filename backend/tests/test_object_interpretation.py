"""Model output is a proposal. Keep the calendar, object quotes and usage independently verifiable."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.api import copilot
from app.chat import object_interpretation as reader
from app.providers.factory import ModelSpec
from app.providers.usage import current


QUESTION = "1050工厂 12月22的teep是多少？"
DAY = "2026-12-24"
FILTER = {"dimension": "工厂", "value": "1050"}
LOOKUP = {"intent": "lookup", "date": "2026-12-22", "date_text": "12月22", "metric": "teep", "filters": [FILTER]}


async def ask(question=QUESTION, *, day=DAY, metric="TEEP", dims=("工厂", "产线")):
    return await reader.interpret(question, business_day=day, metric_name=metric, dimensions=list(dims))


@pytest.fixture
def provider(monkeypatch):
    context = AsyncMock()
    monkeypatch.setattr(reader, "SessionLocal", lambda: context)
    selected = ModelSpec(provider="selected-provider", model="selected-model", thinking="adaptive")
    spec = AsyncMock(return_value=selected)
    monkeypatch.setattr(copilot, "copilot_model_spec", spec)
    response = SimpleNamespace(content=json.dumps(LOOKUP), usage_metadata={"input_tokens": 32, "output_tokens": 15})

    async def reply(messages):
        context.__aexit__.assert_awaited_once()
        assert current() is not None
        return response

    model = SimpleNamespace(ainvoke=AsyncMock(side_effect=reply))
    factory = AsyncMock(return_value=(model, "selected-model"))
    monkeypatch.setattr(reader, "get_chat_model", factory)
    return SimpleNamespace(spec=spec, selected=selected, factory=factory, model=model, response=response)


async def test_only_user_words_and_business_labels_are_sent_without_tools_or_reasoning(provider):
    lookup, usage = await ask()
    assert lookup.model_dump() == LOOKUP
    assert provider.selected.thinking == "adaptive"
    assert provider.spec.await_args.kwargs["max_tokens"] == 384
    spec = provider.factory.await_args.args[1]
    assert (spec.provider, spec.model) == ("selected-provider", "selected-model")
    assert (spec.thinking, spec.temperature, spec.max_retries) == ("off", 0, 0)
    assert 0 < spec.timeout <= 10
    invocation = provider.model.ainvoke.await_args
    assert not invocation.kwargs
    system, user = invocation.args[0]
    assert system.type == "system" and user.type == "human"
    assert json.loads(user.content) == {"业务日": DAY, "指标": "TEEP", "维度": ["工厂", "产线"], "问题": QUESTION}
    assert usage["calls"] == 1 and usage["input_tokens"] == 32 and usage["output_tokens"] == 15
    assert QUESTION not in str(usage)


@pytest.mark.parametrize("question,day,label,dimension,code,quote", [
    ("1050 12月22的teep是多少？", "2027-01-03", "teep", "工厂", "1050", "12月22"),
    ("帮我看一下 1050 在十二月二十二号那天的teep", DAY, "teep", "工厂", "1050", "十二月二十二号"),
    ("0015门店 12月22的实收金额是多少？", DAY, "实收金额", "门店", "0015", "12月22"),
    ("12月22日 1050网点签收件数多少？", DAY, "签收件数", "网点", "1050", "12月22日"),
    ("和盛门店昨天的实收金额是多少？", "2026-12-23", "实收金额", "门店", "和盛", "昨天"),
])
async def test_quoted_object_codes_are_kept_as_strings(provider, question, day, label, dimension, code, quote):
    provider.response.content = json.dumps(dict(LOOKUP, metric=label, date_text=quote,
                                                filters=[dict(dimension=dimension, value=code)]))
    result, _ = await ask(question, day=day, metric=label, dims=[dimension])
    assert result.date == "2026-12-22"
    assert result.filters[0].value == code


async def test_combined_conditions_must_preserve_both_labels_and_values(provider):
    filters = [FILTER, dict(dimension="产线", value="L03")]
    provider.response.content = json.dumps(dict(LOOKUP, filters=filters))
    result, _ = await ask("1050工厂 L03产线 12月22的teep是多少？")
    assert [item.model_dump() for item in result.filters] == filters


@pytest.mark.parametrize("value", ["东城", "东城门店和西城"])
async def test_neither_drop_nor_merge_named_objects(provider, value):
    provider.response.content = json.dumps(dict(LOOKUP, filters=[dict(dimension="门店", value=value)]))
    result, _ = await ask("东城门店和西城门店12月22的teep是多少？", dims=["门店"])
    assert result is None


@pytest.mark.parametrize("answer", [
    {"intent": "other"}, {"intent": "clarify"}, "not JSON",
    '{"intent":"other",' + json.dumps(LOOKUP)[1:],
    dict(LOOKUP, metric="销售额"), dict(LOOKUP, date="2025-12-22"), dict(LOOKUP, date="2026-12-32"),
    dict(LOOKUP, date_text="昨天"), dict(LOOKUP, date_text="工厂 12月22"), dict(LOOKUP, query="SELECT 1"),
    dict(LOOKUP, filters=[]), dict(LOOKUP, filters=[FILTER, FILTER]), dict(LOOKUP, filters=[FILTER] * 5),
    dict(LOOKUP, filters=[dict(FILTER, dimension="地区")]),
    *(dict(LOOKUP, filters=[dict(FILTER, value=value)]) for value in (1050, "105", "9999", "22")),
])
async def test_reject_bad_proposals_without_losing_metering(provider, answer):
    provider.response.content = answer if isinstance(answer, str) else json.dumps(answer)
    result, usage = await ask()
    assert result is None and usage["calls"] == 1


@pytest.mark.parametrize("field", ["tool_calls", "invalid_tool_calls"])
async def test_tools_are_never_accepted(provider, field):
    setattr(provider.response, field, [{"name": "query"}])
    assert (await ask())[0] is None


async def test_legacy_function_call_is_rejected_too(provider):
    provider.response.additional_kwargs = {"function_call": {"name": "query"}}
    assert (await ask())[0] is None


@pytest.mark.parametrize("question", [
    "不含1050工厂 12月22的teep是多少？", "1050工厂和1060工厂 12月22的teep各是多少？",
    "1050工厂 12月22的teep和去年同期比如何？", "1050工厂 12月22的teep是多少？仅看华东",
    "1050 12月22的teep是多少？", "1050工厂 12月22至12月24的teep是多少？",
])
async def test_never_promote_a_partial_lookup(provider, question):
    assert (await ask(question))[0] is None


async def test_hidden_labels_and_missing_dimensions_do_not_use_the_model(provider):
    for labels in ([], ["工厂", "工厂"], ["plant_id"], ["SELECT 1"]):
        assert (await ask(dims=labels))[0] is None
    provider.spec.assert_not_awaited()


async def test_mock_provider_and_failed_selection_defer_to_regular_parser(provider):
    demo = reader.MockChatModel(model_name="mock-fast")
    provider.factory.return_value = (demo, "mock-fast")
    result, usage = await ask()
    assert result is None and usage["calls"] == 0
    provider.factory.side_effect = RuntimeError(QUESTION)
    result, usage = await ask()
    assert result is None and usage["calls"] == 0


async def test_timeout_charges_unfinished_call_and_propagates_external_cancellation(provider, monkeypatch):
    async def hold(messages):
        current().on_chat_model_start({}, messages, run_id=uuid4(), invocation_params={"model": "selected-model"})
        await asyncio.Event().wait()

    monkeypatch.setattr(reader, "_TIMEOUT_SECONDS", 0.05)
    provider.model.ainvoke.side_effect = hold
    result, usage = await asyncio.wait_for(ask(), 1)
    assert result is None and usage["calls"] == usage["unfinished_calls"] == 1
    provider.model.ainvoke.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await ask()


@pytest.mark.parametrize("mention", ["青松门店", "门店青松"])
async def test_verbatim_label_may_be_repeated_in_the_value(provider, mention):
    provider.response.content = json.dumps(dict(LOOKUP, filters=[dict(dimension="门店", value=mention)]))
    result, _ = await ask(mention + " 12月22的teep是多少？", dims=["门店"])
    assert result.filters[0].value == "青松"
