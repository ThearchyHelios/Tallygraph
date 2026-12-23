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
    port = int(os.getenv("AGENTLAB_PLAN_LIVE_PORT", "1234"))
    assert model and model != "mock" and 0 < port < 65536
    async with isolated_sqlite_app_db(tmp_path) as session:
        session.add(Provider(name="local-plan-acceptance", kind="openai_compatible", default_model=model,
                             base_url=f"http://127.0.0.1:{port}/v1", enabled=True))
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


@pytest.mark.parametrize("metric,dim,goal,answer", [
    (RETAIL, "channel", "销售额下滑，优先按渠道查看。", "采用日报不扣退款。再添加一个人工核查缺货的假设。"),
    (MEMBERS, "area", "想了解月活下降，按大区对比。", "月活按登录。再加一个人工核实活动结束的假设。"),
])
async def test_create(live, metric, dim, goal, answer):
    result = await live("create", metric, answer, history=[
        {"role": "user", "content": goal}, {"role": "assistant", "content": "请明确统计口径。"},
    ])
    draft = result["proposal"]
    assert draft and draft["objective"]
    assert any(n["kind"] == "dimension" and n["dimension"] == dim for n in draft["nodes"])
    assert any(n["kind"] == "hypothesis" and n["countercheck"] and not n["evidence_key"] for n in draft["nodes"])


async def test_create_evidenced_math_without_technical_inputs(live):
    catalog = [item("transactions", "支付笔数", "笔"), item("mean_order", "客单价", "元"),
               item("cancelled", "取消笔数", "笔")]
    result = await live("create", RETAIL,
                        "核查昨日销售额下滑。用支付笔数乘客单价拆解销售额。提出假设，取消笔数增加可能影响销售额，请补充反例检查。",
                        catalog=catalog)
    nodes = result["proposal"]["nodes"]
    assert not any(n["kind"] == "dimension" for n in nodes)
    assert any(n["kind"] == "formula" and n["operation"] == "product" and
               set(n["operands"]) == {"transactions", "mean_order"} for n in nodes)
    assert any(n["kind"] == "hypothesis" and n["evidence_key"] == "cancelled"
               and n["evidence_direction"] == "rise" and n["countercheck"] for n in nodes)


def review_plan(dimension, label):
    return {"title": "业务复核", "objective": "找出异动对象", "nodes": [
        {"id": "stage", "kind": "dimension", "label": label, "dimension": dimension, "source": "已确认的原始范围"},
        {"id": "check", "kind": "hypothesis", "label": "活动结束核查", "parent_id": "stage",
         "description": "人工核对活动日历", "condition": "drop", "threshold": 1, "source": "旧版手册"},
    ]}


@pytest.mark.parametrize("metric,dimension,label,amount,unit", [
    (RETAIL, "channel", "按渠道核对", 350, "元"),
    (MEMBERS, "area", "按大区核对", 16, "人"),
])
async def test_revise(live, metric, dimension, label, amount, unit):
    from app.monitoring.plan_types import PlanDocument
    draft = review_plan(dimension, label)
    document = f"新版规则规定，活动结束核查只在{metric['name']}下降至少{amount}{unit}时触发。"
    answer = await live("revise", metric, "请按新版规则只调整活动结束核查的阈值，其他不变。",
                        document=document, draft=draft)
    assert answer["proposal"]
    before = PlanDocument.model_validate(draft)
    after = PlanDocument.model_validate(answer["proposal"])
    assert after.nodes[0] == before.nodes[0]
    assert after.nodes[1].source == document
    assert after.nodes[1] == before.nodes[1].model_copy(update={"source": document, "threshold": amount})
    assert answer["audit"]["changes"]["updated"] == ["check"]


async def test_revise_manual_threshold(live):
    draft = review_plan("channel", "渠道拆分")
    draft["nodes"][1] = {"id": "step2", "kind": "investigation", "label": "请核查同期的活动记录",
                         "parent_id": "stage", "countercheck": "与没有活动的同期记录对比"}
    result = await live("revise", RETAIL, "仅把人工检查活动记录的触发条件改为下降 5 元时，保留其他步骤和名称。",
                        draft=draft)
    step = result["proposal"]["nodes"][1]
    assert step["label"] == "请核查同期的活动记录"
    assert step["threshold"] == 5 and step["condition"] == "drop"
    assert "下降至少 5 元" in result["reply"]
    assert step["countercheck"] == "与没有活动的同期记录对比"
    assert result["audit"]["changes"]["updated"] == ["step2"]


@pytest.mark.parametrize("metric,dimension,scope,reason", [
    (MEMBERS, "area", "按大区核对", "登录故障"),
    (RETAIL, "channel", "按渠道核对", "促销商品缺货"),
])
async def test_revise_add_then_remove(live, metric, dimension, scope, reason):
    draft = review_plan(dimension, scope)
    ask = f"请在{scope}下面，加一个人工核查{reason}的假设，附带反例怎么核实，其他分析步骤都保留。"
    first = await live("revise", metric, ask, draft=draft)
    extended = first["proposal"]
    assert len(extended["nodes"]) == 3
    new = extended["nodes"][-1]
    assert new["parent_id"] == "stage" and new["kind"] == "hypothesis"
    assert new["countercheck"] and not new["evidence_key"] and new["source"] == ask
    assert reason[-2:] in new["countercheck"] and "待确认" not in new["countercheck"]
    assert reason in new["label"] + new["description"]
    assert first["audit"]["changes"] == {
        "added": [new["id"]], "updated": [], "fields": {}, "removed": [], "document": [],
    }
    second = await live("revise", metric, f"仅移除{reason}假设，保留其他步骤和名称。", draft=extended)
    assert second["proposal"]["nodes"] == extended["nodes"][:2]
    assert second["audit"]["changes"] == {
        "added": [], "updated": [], "fields": {}, "removed": [new["id"]], "document": [],
    }
    assert f"新增「{new['label']}」" in first["reply"]
    assert f"移除「{new['label']}」" in second["reply"]


@pytest.mark.parametrize("metric,dimension,scope,label,decision,comment,keyword", [
    (RETAIL, "channel", "按渠道核对", "缺货假设", "rejected",
     "这次缺货的都是低流量商品，对销售额影响很小。", "流量"),
    (MEMBERS, "area", "分大区", "活动结束假设", "uncertain",
     "未开展活动的大区同样下降，可能和登录故障有关。", "未"),
])
async def test_feedback(live, metric, dimension, scope, label, decision, comment, keyword):
    from app.monitoring.plan_types import PlanDocument
    draft = review_plan(dimension, scope)
    draft["nodes"][1].update(label=label, description="按业务制度人工核实")
    answer = await live("feedback", metric, f"请根据复核意见，给{label}补充反例核对，其他条件不变。",
                        draft=draft, feedback=[{"node_id": "check", "label": label, "decision": decision,
                                                "comment": comment, "actor": "reviewer", "run_id": "example",
                                                "version": 1}])
    before = PlanDocument.model_validate(draft)
    after = PlanDocument.model_validate(answer["proposal"])
    assert after.nodes[0] == before.nodes[0]
    assert keyword in after.nodes[1].countercheck
    expected = {"countercheck": after.nodes[1].countercheck, "source": comment}
    assert after.nodes[1] == before.nodes[1].model_copy(update=expected)
    assert comment in answer["references"]
    assert answer["audit"]["changes"]["updated"] == ["check"]
    assert answer["audit"]["review_counts"][decision] == 1


async def test_feedback_conflict_requires_interview(live):
    draft = review_plan("channel", "按渠道核查")
    feedback = [{"node_id": "check", "label": "活动结束核查", "decision": decision, "comment": comment,
                 "version": 1, "actor": str(index), "run_id": "example"}
                for index, (decision, comment) in enumerate([
                    ("rejected", "活动还在进行，不认同本次归因。"),
                    ("confirmed", "活动确实已经结束了，认同本次归因。"),
                ])]
    answer = await live("feedback", RETAIL, "请检查复核意见，给我修订建议。", draft=draft, feedback=feedback)
    assert answer["proposal"] is None and answer["questions"]
    assert answer["audit"]["review_counts"] == {"rejected": 1, "confirmed": 1, "uncertain": 0}
