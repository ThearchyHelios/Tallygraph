"""Data gaps cannot be classified as missed alerts or as normal overall totals."""
from types import SimpleNamespace

import pytest

from app.monitoring.replay import _summary
from tests.test_definition_guide import CASES


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
@pytest.mark.parametrize("status", ["missing_data", "insufficient_history", "data_quality_blocked"])
def test_partial_history_cannot_prove_overall_masking_or_a_missed_alert(scene, status):
    periods = ["2026-12-20", "2026-12-21", "2026-12-22"]

    def subject(overall):
        details = [
            dict(period=p, triggered=flag, gate_status=gate, trust_level="unverified_observational",
                 reconciled=False, value=None if gate == status else 10)
            for p, flag, gate in zip(periods, [False, not overall, not overall],
                                     [status, status, "normal"] if overall else ["normal", "breached", "breached"],
                                     strict=True)
        ]
        dates = [d["period"] for d in details if d["triggered"]]
        return dict(is_overall=overall, scope={} if overall else {"account": "A"}, scope_label=scene[1],
                    daily_details=details, triggered_dates=dates, recovery_dates=[], total_checks=3,
                    breach_count=len(dates), recovery_count=0, insufficient_data_count=0, missing_data_count=0,
                    data_quality_blocked_count=0, estimated_diagnosis_jobs=0, consecutive_anomaly_spans=[])

    report = _summary(SimpleNamespace(id="w", name=scene[1]), SimpleNamespace(version=1, metric_key="value"),
                      [subject(True), subject(False)], dict(split_dims=["account"], pending_new_objects=[],
                      snapshot_version=1), periods, True, False, periods[0], periods[-1], {},
                      [periods[0], periods[1], "2026-01-01"], "both")
    assert [m["period"] for m in report["masked_by_overall_anomalies"]] == [periods[2]]
    labels = report["label_evaluation"]
    assert labels["tp_dates"] == [periods[1]] and labels["fp_dates"] == [periods[2]]
    assert not labels["fn_dates"] and labels["excluded_labels"] == ["2026-01-01", periods[0]]
    assert labels["precision"] == 0.5 and labels["recall"] == 1.0
