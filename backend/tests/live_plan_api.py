"""Opt-in, actual model, isolated business catalog. No pre-filled response or online fallback."""
import json
import os

from app.db.models import Provider
from tests.test_attribution_plans import PATH, api, prepare
from tests.test_modeling_onboarding import iso_env  # noqa: F401


async def add_model(session):
    model = os.environ["AGENTLAB_PLAN_LIVE_MODEL"]
    port = int(os.getenv("AGENTLAB_PLAN_LIVE_PORT", "1234"))
    session.add(Provider(name="plan-chat", kind="openai_compatible", default_model=model,
                         base_url=f"http://127.0.0.1:{port}/v1", enabled=True))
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


async def test_live_dialog_and_explicit_save(iso_env):
    session, client, _ = iso_env
    key, _ = await prepare(client)
    await add_model(session)
    draft = {"title": "用户增长变化分析", "objective": "找到下降的区域", "nodes": []}
    result = await ask(client, metric_key=key, mode="create", draft=draft, history=[
        {"role": "user", "content": "按区域比较月活用户变化。"},
        {"role": "assistant", "content": "活跃如何确认？需要核查什么情况？"},
    ], message="使用已经发布的月活口径。先按区域拆分，再把活动结束列为人工核查的假设。")
    assert not (await api(client, "GET", PATH))["plans"]
    proposal = result["proposal"]
    assert any(n["kind"] == "dimension" and n["dimension"] == "region" for n in proposal["nodes"])
    assert any(n["kind"] == "hypothesis" and n["countercheck"] for n in proposal["nodes"])
    saved = await api(client, "POST", PATH, json={"metric_key": key, "draft": proposal})
    assert saved["draft"] == proposal and saved["active_version"] is None
