"""Negative cases complement the separate, explicit live model journeys."""
import json

import pytest
from pydantic import ValidationError

from app.monitoring.plan_assistant import _answer, _catalog, _materials, assist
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
           "proposal": {"title": "区域复核", "nodes": [{"id": "a", "label": "按渠道", **node}]}}
    return _answer(json.dumps(raw), {"m1": "按渠道核算销售额。"},
                   catalog=[{"key": "total", "dimensions": [{"key": "channel"}]}, {"key": "net"}])


@pytest.mark.parametrize("node", [
    {"kind": "dimension", "dimension": "not_visible"},
    {"kind": "hypothesis", "evidence_key": "cross_source"},
    {"kind": "hypothesis", "evidence_key": "total"},
    {"kind": "hypothesis", "source": "unknown"},
    {"kind": "investigation", "parent_id": "a"},
    {"kind": "formula", "operands": ["net", "net"]},
    {"kind": "formula", "operands": ["net", "total"]},
    {"kind": "formula", "operands": ["net", "missing"]},
    {"kind": "hypothesis", "threshold": "2"},
])
def test_draft_never_binds_unknown_keys_or_cites_invented_material(node):
    with pytest.raises(ValueError):
        _suggest(node)


def test_draft_uses_business_quote_selected_from_source():
    result = _suggest({"kind": "dimension", "dimension": "channel", "source": "m1"})
    assert result["proposal"]["nodes"][0]["source"] == "按渠道核算销售额。"
