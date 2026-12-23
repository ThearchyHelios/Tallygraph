"""Opt-in, actual model, isolated business catalog. No pre-filled response or online fallback."""
import json
import os

from app.db.models import Provider
from tests.test_attribution_plans import PATH, api, prepare
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def add_model(session):
    model = os.environ["AGENTLAB_PLAN_LIVE_MODEL"]
    session.add(Provider(name="plan-chat", kind="openai_compatible", default_model=model,
                         base_url="http://127.0.0.1:1234/v1", enabled=True))
    await session.commit()


async def ask(client, **data):
    answer = await api(client, "POST", PATH + "/assist", json=data, timeout=120)
    assert answer["audit"]["model_name"] == os.environ["AGENTLAB_PLAN_LIVE_MODEL"]
    assert answer["audit"]["provider_kind"] == "real" and answer["audit"]["is_real_llm"]
    print(json.dumps(answer, ensure_ascii=False))
    return answer


async def test_live_document_to_business_question(iso_env):
    session, client, _ = iso_env
    await add_model(session)
    key, draft = await prepare(client, "客服评分", "weighted_average", "分")
    text = "回访评分按答卷人数加权。有人希望只看付费客户，也有人希望看全部客户。需要先确认客户范围。"
    doc = await api(client, "POST", PATH + "/document", files={"file": ("客服.md", text.encode(), "text/markdown")})
    assert doc["text"] == text
    result = await ask(client, metric_key=key, mode="extract", draft=draft,
                       message="分析客服评分下降，先帮我确认统计范围。", document=doc["text"])
    assert result["questions"] and "客户" in str(result["questions"])
    assert text in result["references"] and not result["proposal"]
    assert not (await api(client, "GET", PATH))["plans"]
