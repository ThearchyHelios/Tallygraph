"""Negative cases complement the separate, explicit live model journeys."""
import json

import pytest
from pydantic import ValidationError

from app.monitoring.plan_assistant import _answer, _catalog, _materials, _reviews, assist
from app.monitoring.plan_types import PlanDocument
from tests.appdb import isolated_sqlite_app_db


def test_only_same_period_and_source_semantic_names_go_to_model():
    root = {"key": "consumption", "name": "本季耗电", "unit": "度", "grain": "month", "source_id": "local",
            "sql_expression": "mystery", "dimensions": [{"key": "area", "label": "区域", "column": "secret"}]}
    result = _catalog(root, [root, {**root, "key": "hidden", "source_id": "other"},
                            {**root, "key": "wrong", "grain": "day"}])
    assert result == [{"key": "consumption", "name": "本季耗电", "unit": "度", "grain": "month",
                       "dimensions": [{"key": "area", "label": "区域"}]}]


def test_only_user_and_document_may_be_cited():
    materials = _materials("下降时查缺货。", "取消订单不计。", [
        {"role": "user", "content": "调查销售额"},
        {"role": "assistant", "content": "错算取消订单"},
    ])
    assert list(materials.values()) == ["调查销售额", "取消订单不计。", "下降时查缺货。"]
    raw = json.dumps({"reply": "退款如何处理？", "questions": [], "proposal": None, "references": list(materials)})
    assert _answer(raw, materials)["references"] == list(materials.values())


@pytest.mark.parametrize("changes", [
    {"references": []}, {"references": ["missing"]}, {"query": "unavailable"},
    {"reply": "SELECT * FROM cards"}, {"reply": "<script>alert(1)</script>"},
    {"questions": [{"question": "能否发布？", "publish": True}]}, {"proposal": {"nodes": []}},
])
def test_model_output_is_closed_and_references_are_checked(changes):
    raw = {"reply": "看看满意度", "references": ["m1"], **changes}
    with pytest.raises((ValidationError, ValueError)):
        _answer(json.dumps(raw), {"m1": "调查满意度下降"})


async def test_offline_must_never_return_synthetic_advice(tmp_path):
    metric = {"key": "time", "name": "时长", "grain": "day", "unit": "分钟", "source_id": "hospital"}
    async with isolated_sqlite_app_db(tmp_path) as session:
        with pytest.raises(RuntimeError, match="真实模型"):
            await assist(session, mode="extract", metric=metric, catalog=[metric], message="调查挂号等待时长",
                         document="", draft={}, history=[], feedback=[])


def _suggest(node):
    raw = {"reply": "供核对", "references": ["m1"],
           "proposal": {"title": "区域复核", "nodes": [{"id": "a", "label": "按渠道", "source": "m1", **node}]}}
    return _answer(json.dumps(raw), {"m1": "按渠道核算销售额。"},
                   catalog=[{"key": "total", "dimensions": [{"key": "channel"}]}, {"key": "net"}])


@pytest.mark.parametrize("node", [
    {"kind": "dimension", "dimension": "not_visible"},
    {"kind": "dimension", "dimension": "channel", "evidence_key": "net"},
    {"kind": "hypothesis", "dimension": "channel"},
    {"kind": "investigation", "operands": ["net"]},
    {"kind": "hypothesis", "source": ""},
    {"kind": "hypothesis", "evidence_key": "cross_source"},
    {"kind": "hypothesis", "evidence_key": "total"},
    {"kind": "hypothesis", "source": "unknown"},
    {"kind": "investigation", "parent_id": "a"},
    {"kind": "formula", "operands": ["net", "net"]},
    {"kind": "formula", "operands": ["net", "total"]},
    {"kind": "formula", "operands": ["net", "missing"]},
    {"kind": "hypothesis", "threshold": 3},
    {"kind": "hypothesis", "threshold": "2"},
])
def test_draft_never_binds_unknown_keys_or_cites_invented_material(node):
    with pytest.raises(ValueError):
        _suggest(node)


def test_draft_uses_business_quote_selected_from_source():
    result = _suggest({"kind": "dimension", "dimension": "channel", "source": "m1",
                       "countercheck": "核查渠道归类是否调整。"})
    assert result["proposal"]["nodes"][0]["source"] == "按渠道核算销售额。"
    assert result["proposal"]["nodes"][0]["countercheck"] == "核查渠道归类是否调整。"


def _revise(patch, **overrides):
    prior = PlanDocument.model_validate({"title": "核对满意度", "nodes": [
        {"id": "a", "label": "按渠道", "kind": "dimension", "dimension": "channel", "source": "原制度"},
        {"id": "b", "label": "核查排班", "kind": "investigation", "parent_id": "a", "source": "最初的要求"},
    ]})
    raw = {"reply": "建议核实排班", "references": ["m1"], "proposal": patch, **overrides}
    answer = _answer(json.dumps(raw), {"m1": "仅将排班条件改成下降三分。"},
                     catalog=[{"key": "rating", "dimensions": [{"key": "channel"}]}], previous=prior)
    return prior, PlanDocument.model_validate(answer["proposal"])


def test_revision_preserves_unedited_siblings_fields_and_existing_citations():
    prior, after = _revise({"edits": [{"id": "b", "condition": "drop", "threshold": 3, "source": "m1"}]})
    assert after.nodes[0] == prior.nodes[0]
    assert prior.nodes[1].source == "最初的要求"
    assert after.nodes[1] == prior.nodes[1].model_copy(update={
        "condition": "drop", "threshold": 3, "source": "仅将排班条件改成下降三分。",
    })


@pytest.mark.parametrize("patch", [
    {"remove": ["a"]}, {"remove": ["missing"]}, {"remove": ["b", "b"]}, {"remove": ["a", "b"]},
    {"remove": ["b"], "add": [{"id": "b", "label": "偷换步骤", "kind": "hypothesis"}]},
    {"remove": ["b"], "edits": [{"id": "b", "threshold": 2}]},
    {"edits": [{"id": "a", "label": "甲"}, {"id": "a", "label": "乙"}]},
    {"edits": [{"id": "x", "label": "冒名"}]},
    {"edits": [{"id": "b", "kind": "formula"}]},
    {"edits": [{"id": "a", "dimension": "unknown"}]},
    {"edits": [{"id": "b", "metric_key": "hidden"}]},
    {"edits": [{"id": "b", "label": "新名", "source": "新规第十二条"}]},
    {"edits": [{"id": "b", "published": True}]}, {"active_version": 3}, {"nodes": []},
])
def test_revision_cannot_replace_steps_or_bypass_limits(patch):
    with pytest.raises(ValueError):
        _revise(patch)


def test_revision_reply_must_not_claim_publication():
    with pytest.raises(ValueError):
        _revise({}, reply="我已发布新版。")


def test_revision_description_is_built_from_applied_fields_even_when_model_claims_deletion():
    prior = PlanDocument.model_validate({"title": "转化率异常", "nodes": [
        {"id": "stage", "kind": "dimension", "label": "按渠道", "dimension": "channel"},
        {"id": "check", "kind": "hypothesis", "label": "登录故障", "parent_id": "stage"},
    ]})
    catalog = [{"key": "rate", "unit": "%", "dimensions": [{"key": "channel"}]}]
    raw = {"reply": "已移除登录故障假设。", "references": ["m1"], "proposal": {"edits": [
        {"id": "check", "condition": "drop", "threshold": 2, "source": "m1"},
    ]}}
    materials = {"m1": "修改触发条件。"}
    answer = _answer(json.dumps(raw), materials, catalog=catalog, previous=prior)
    assert "移除" not in answer["reply"] and "下降至少 2 个百分点" in answer["reply"]
    assert "登录故障" in answer["reply"] and answer["changes"]["removed"] == []
    raw.update(reply="建议补充调查。", proposal={"remove": ["check"]})
    answer = _answer(json.dumps(raw), materials, catalog=catalog, previous=prior)
    assert "移除「登录故障」" in answer["reply"] and "补充" not in answer["reply"]
    assert answer["changes"]["removed"] == ["check"]


def test_revision_clarification_is_retained_when_there_is_no_patch():
    raw = {"reply": "请确认需要调整哪个步骤。", "references": ["m1"],
           "questions": [{"question": "请指定对象。", "options": ["区域", "渠道"]}], "proposal": None}
    answer = _answer(json.dumps(raw), {"m1": "修改一下。"}, catalog=[{"key": "amount"}],
                     previous=PlanDocument(title="业务复核"))
    assert answer["reply"] == raw["reply"] and answer["questions"] == raw["questions"]
    assert "changes" not in answer and answer["proposal"] is None


def _review_data():
    prior = PlanDocument.model_validate({"title": "调查排队时长", "nodes": [
        {"id": "a", "label": "疑似接待不足", "kind": "hypothesis"},
        {"id": "b", "label": "核查排班", "kind": "investigation", "parent_id": "a"},
    ]})
    comment = {"node_id": "a", "label": "疑似接待不足", "comment": "现场接待人员并未减少。",
               "decision": "rejected", "actor": "private", "run_id": "hidden", "version": 2}
    return prior, comment


def test_feedback_preserves_long_comments_but_excludes_private_and_stale_fields():
    prior, comment = _review_data()
    comment["comment"] *= 100
    materials = {}
    reviews = _reviews(prior, [comment, {**comment, "label": "步骤已变更"}], materials)
    assert reviews == [{"node_id": "a", "decision": "rejected", "version": 2, "sources": list(materials)}]
    assert "".join(materials.values()) == comment["comment"]
    assert max(map(len, materials.values())) <= 400
    for missing in [[], [{**comment, "comment": ""}], [{**comment, "node_id": "old"}]]:
        with pytest.raises(ValueError, match="具体复核意见"):
            _reviews(prior, missing, {})


@pytest.mark.parametrize("change", [
    {"id": "b"}, {"source": "m1"}, {"name": "其他"}, {"label": "其他"},
    {"threshold": 5}, {"description": ""}, {"evidence_key": "total"}, {"condition": "drop"},
])
def test_feedback_must_match_node_and_only_change_narrative_fields(change):
    prior, comment = _review_data()
    materials = {"m1": "请按复核修改。"}
    reviews = _reviews(prior, [comment], materials)
    edit = {"id": "a", "source": "f1", "countercheck": "核查其他时段。", **change}
    raw = {"reply": "建议补充核查", "references": ["f1", "m1"], "proposal": {"edits": [edit]}}
    with pytest.raises(ValueError):
        _answer(json.dumps(raw), materials, catalog=[{"key": "total"}], previous=prior, reviews=reviews)


@pytest.mark.parametrize("override", [
    {"remove": ["b"]}, {"title": "更换标题"}, {"objective": "调整目标"},
    {"add": [{"id": "c", "kind": "hypothesis", "label": "新增假设"}]},
])
def test_feedback_cannot_delete_add_or_change_objective(override):
    prior, comment = _review_data()
    materials = {}
    reviews = _reviews(prior, [comment], materials)
    edit = {"id": "a", "source": "f1", "countercheck": "与其他时段对照。"}
    raw = {"reply": "建议复查", "references": ["f1"], "proposal": {"edits": [edit], **override}}
    with pytest.raises(ValueError):
        _answer(json.dumps(raw), materials, catalog=[{"key": "total"}], previous=prior, reviews=reviews)


def test_conflicting_reviews_cannot_be_silently_resolved_by_model():
    prior, comment = _review_data()
    materials = {}
    reviews = _reviews(prior, [comment, {**comment, "decision": "confirmed", "comment": "确实无人接待。"}],
                       materials)
    edit = {"id": "a", "source": "f1", "description": "核实后续排班。"}
    raw = {"reply": "建议补充", "references": ["f1"], "proposal": {"edits": [edit]}}
    with pytest.raises(ValueError, match="conflicting review"):
        _answer(json.dumps(raw), materials, catalog=[{"key": "total"}], previous=prior, reviews=reviews)
