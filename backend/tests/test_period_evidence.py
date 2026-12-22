from types import SimpleNamespace

import pytest

from app.domain_packs.registry import select_pack
from app.modeling.maintenance import _extract_v2_rules_from_text
from app.modeling.period_evidence import evidence, period_question, proposals


@pytest.mark.parametrize("text", [
    "夜班按开班日归属，不使用工厂日历。",
    "工厂日历只用于跳过假期，产量按开班日核算。",
    "夜班不按结束日统计，而是按开班日核算。",
])
def test_negated_and_secondary_purposes_do_not_change_grouping(text):
    assert _extract_v2_rules_from_text(text)["cross_day_attribution"] == "shift_start_date"


def test_distinct_evidence_reaches_confirmation_only():
    text = "夜班按开班日归属，旧规范按结束日统计。"
    domain = select_pack(text=text)
    assert "cross_day_attribution" not in _extract_v2_rules_from_text(text)
    q = period_question(evidence(text, domain), domain, {"start_ts_column": "x"}, False)
    assert q["category"] == "conflict"
    assert q["recommended_option"] == "shift_start_date"
    assert any("阻止发布" in o["business_effect"] for o in q["options"] if o["key"] == "shift_end_date")


def test_logistics_auxiliary_date_does_not_become_grouping_or_manufacturing_question():
    text = "订单准时履约率 SLA = 准时送达订单数 / 总订单数 × 100%。按发货日统计。签收日只用于核对是否准时，不用于统计分组。"
    domain = select_pack(text=text)
    docs = [SimpleNamespace(raw_text=text, doc_role="business_spec", id="a", title="定义", version_label="1"),
            SimpleNamespace(raw_text="按工厂日历归属", doc_role="reference_answer")]
    rows = proposals(docs, domain, [{"strategy": "interval_end", "quote": "签收日只用于核对是否准时"}])
    assert [r["term"] for r in rows] == ["发货日"]
    q = period_question(rows, domain, {"date_column": "d"}, False)
    assert q["question_key"] == "confirm_grouping_date"
    assert not any(word in str(q) for word in ("工厂", "夜班", "开班", "签收", "shift", "factory"))
    assert "发货日" in str(q)
    assert q["category"] == "business_rule"


def test_grounded_model_only_introduces_new_vocabulary_as_proposal():
    phrase = "按照封箱时刻归属"
    hints = [{"strategy": "calendar_lookup", "quote": "按日历统计"},
             {"strategy": "interval_start", "quote": phrase}]
    rows = evidence(f"{phrase}。不按日历统计。", select_pack(), hints)
    assert len(rows) == 1 and rows[0]["source"] == "model"
    assert rows[0]["strategy"] == "interval_start"
