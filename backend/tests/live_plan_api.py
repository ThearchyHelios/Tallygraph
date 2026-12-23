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
    if result["proposal"] is None:
        # The interview may need to clarify whether an event has a known direction.
        questions = result["questions"]
        assert questions and any("活动" in q["question"] for q in questions), result
        result = await ask(client, metric_key=key, mode="create", draft=draft, history=[
            {"role": "user", "content": "使用已经发布的月活口径。先按区域拆分，再把活动结束列为人工核查的假设。"},
            {"role": "assistant", "content": "\n".join(q["question"] for q in questions)},
        ], message="活动结束可能使月活下降，尚无独立证据，先保留为人工核查的假设。请生成方案。")
        assert not (await api(client, "GET", PATH))["plans"]
    proposal = result["proposal"]
    assert proposal, result
    assert any(n["kind"] == "dimension" and n["dimension"] == "region" for n in proposal["nodes"])
    assert any(n["kind"] == "hypothesis" and n["countercheck"] for n in proposal["nodes"])
    saved = await api(client, "POST", PATH, json={"metric_key": key, "draft": proposal})
    assert saved["draft"] == proposal and saved["active_version"] is None


async def test_live_workbook_formula_to_published_evidence(iso_env):
    from tests.test_plan_engine import retail
    from tests.test_plan_trials import action, GOOD

    session, client, _ = iso_env
    total, count, average = await retail(session, client)
    await add_model(session)
    reply = await ask(client, metric_key=total, mode="create", draft={"title": "门店营业额月度复盘"},
                      message="用支付单量乘平均交易金额拆解门店营业额的变化。只需要这一个乘法拆解步骤。")
    proposal = reply["proposal"]
    formula, = proposal["nodes"]
    assert formula["kind"] == "formula" and formula["operation"] == "product"
    assert set(formula["operands"]) == {count, average}
    start = await api(client, "POST", PATH, json={"metric_key": total, "draft": proposal})
    assert not start["issues"]
    path = PATH + "/" + start["id"]
    trial = await action(client, path, start, "trial", pairs=[GOOD])
    result, = trial["runs"][0]["pairs"][0]["results"]
    assert result["status"] == "verified"
    assert sorted(c["contribution"] for c in result["contributions"]) == [-21, 13]
    released = await action(client, path, trial, "publish", reason="支付单量与平均交易金额合计解释下降 8 元")
    assert released["versions"][0]["draft"] == proposal


async def test_live_answer_to_a_prior_direction_question(iso_env):
    session, client, _ = iso_env
    key, _ = await prepare(client)
    await add_model(session)
    answer = "活动结束可能使月活下降，尚无独立证据，先保留为人工核查的假设。请生成方案。"
    result = await ask(client, metric_key=key, mode="create",
                      draft={"title": "用户增长变化分析", "objective": "找到下降的区域", "nodes": []},
                      history=[{"role": "user", "content": "使用已经发布的月活口径。先按区域拆分，再把活动结束列为人工核查的假设。"},
                               {"role": "assistant", "content": "活动结束对月活的影响预期是上升、下降还是不确定？"}],
                      message=answer)
    assert result["proposal"] and not any("影响预期" in q["question"] for q in result["questions"])
    assert any(n["kind"] == "hypothesis" and not n["evidence_key"] for n in result["proposal"]["nodes"])
    assert not (await api(client, "GET", PATH))["plans"]
