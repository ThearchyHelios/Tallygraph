"""Explicit local real-model acceptance. No credentials, business data or paid endpoints.

AGENTLAB_PLAN_LIVE_MODEL=qwen3.6-35b-a3b-m105 python -m pytest -o addopts= -s tests/live_plan_assistant.py
"""
import json
import os

import pytest
import pytest_asyncio

from app.db.models import Provider
from app.monitoring.plan_assistant import assist
from tests.appdb import isolated_sqlite_app_db


pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(loop_scope="module")
async def live(tmp_path):
    model = os.environ["AGENTLAB_PLAN_LIVE_MODEL"]
    assert model and model != "mock"
    async with isolated_sqlite_app_db(tmp_path) as session:
        session.add(Provider(name="local-plan-acceptance", kind="openai_compatible", default_model=model,
                             base_url="http://127.0.0.1:1234/v1", enabled=True))
        await session.commit()

        async def ask(mode, metric, message, *, document="", history=(), draft=None, catalog=(), feedback=()):
            result = await assist(
                session, mode=mode, metric=metric, message=message, document=document, draft=draft or {},
                catalog=list(catalog), feedback=list(feedback), history=list(history),
            )
            audit = result["audit"]
            print(json.dumps(result, ensure_ascii=False))
            assert audit["provider_kind"] == "real" and audit["is_real_llm"] and audit["model_name"] == model
            assert audit["usage"]["calls"] == 1 and audit["usage"]["output_tokens"] > 0
            return result
        yield ask


def item(key, name, unit, dimensions=(), grain="day"):
    return {"key": key, "name": name, "unit": unit, "grain": grain, "source_id": "demo",
            "dimensions": [{"key": k, "label": label} for k, label in dimensions]}


RETAIL = item("revenue", "销售额", "元", [("channel", "渠道"), ("region", "地区")])
MEMBERS = item("visitors", "月活用户", "人", [("area", "大区")], grain="month")


@pytest.mark.parametrize("metric,message,doc,term", [
    (RETAIL, "我想知道昨天销售额为什么下滑。", "经营日报不扣退款，财务月报要求扣掉退款。请先问我按哪个口径。", "退款"),
    (MEMBERS, "帮我了解月活用户为什么下降。", "团队对活跃标准有分歧，有人说登录即可，有人说要下单。请我先确认。", "登录"),
])
async def test_extract(live, metric, message, doc, term):
    result = await live("extract", metric, message, document=doc)
    assert result["proposal"] is None and result["questions"]
    assert term in json.dumps(result["questions"], ensure_ascii=False)
    assert doc in result["references"]
