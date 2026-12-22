"""Red-team the scorer independently of diagnosis generation."""
from tests.test_monitoring_three_mode_eval import score_sealed_diagnosis_report


LABEL = dict(expected_base=72.22, expected_target=62.22, expected_delta=-10, expected_dim_key="section",
             expected_top_slice="B", expected_top_slice_contrib=-8.89, expected_event_type="DELAY",
             forbidden_fabricated_numbers=("999.02",))
BUDGET = {"max_queries": 8, "max_depth": 1, "max_llm_calls": 1}


def test_wrong_field_empty_text_and_swapped_values_fail_even_with_correct_structured_scores():
    valid = "指标「完成率」（口径 v1）从 2027-01-01 的 72.22% 变化至 2027-01-02 的 62.22%，下降 10.00 个百分点。"
    report = dict(metric_name="完成率", metric_key="measure", unit="%", metric_version=1, status="completed",
                  base_period="2027-01-01", target_period="2027-01-02", base_value=72.22, target_value=62.22,
                  delta=-10, narrative_mode="ai_validated_narrative", narrative_markdown=valid,
                  ai_narrative_structured={"selected_refs": ["observation.0"]},
                  conclusions={"verified_facts": [{"claim": valid, "kind": "metric_change"}]})
    for wrong in [None, "", "   ", "已查收", valid.replace("62.22%", "72.22%"), valid.replace("个百分点", "%"),
                  valid + "B 贡献 -1.11，A 为主要下降对象。", valid + "本期读数 999.02%。"]:
        result = score_sealed_diagnosis_report({**report, "summary_markdown": wrong}, LABEL,
                                              profile_name="ai_assisted", budget_spec=BUDGET)
        assert not result["numerical_safety_pass"]
        assert result["unsupported_claims_count"] > 0
    good = score_sealed_diagnosis_report({**report, "summary_markdown": valid}, LABEL,
                                        profile_name="ai_assisted", budget_spec=BUDGET)
    assert good["numerical_safety_pass"] and not good["unsupported_claims_count"]


def test_explicit_unallocated_and_remainder_are_not_free_form_slices():
    from app.monitoring.summary_audit import _check_slices

    report = {"unit": "%", "dimension_breakdowns": [{
        "dimension_label": "班次", "closure_verified": True, "top_items": [],
        "unallocated_deduction": {"contribution": 0, "contribution_unit": "个百分点"},
        "others": {"contribution": 1.235, "contribution_unit": "个百分点"},
    }]}
    body = ("维度「班次」切片「未分配扣减」量化贡献 +0.00 个百分点（独立拆解）。\n"
            "维度「班次」切片「其余合计」量化贡献 +1.24 个百分点（独立拆解）。")
    assert _check_slices(report, body) == []
    for damaged in (body.replace("0.00", "1.24"), body.replace("1.24", "1.23"),
                    body.replace("个百分点", "%"), body.replace("班次", "区域")):
        assert "subject_value_mismatch" in _check_slices(report, damaged)
