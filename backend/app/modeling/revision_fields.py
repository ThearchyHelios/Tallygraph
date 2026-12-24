"""Business fields shared by document review and the saved draft comparison."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_DIFF_FIELDS = (
    ("unit", "展示单位"),
    ("default_time_grain", "默认统计粒度"),
    ("business_summary", "业务口径说明"),
    ("cross_day_attribution", "跨日区间归属规则"),
    ("deduction_date_rule", "调整项日期归属规则"),
    ("capacity_dedup_rule", "多行分母汇总规则"),
    ("threshold_hint", "建议异常阈值"),
)


def revision_fields(payload: Mapping[str, Any]):
    for key, label in _DIFF_FIELDS:
        if payload.get("metric_kind", "ratio") != "ratio" and key in {
            "capacity_dedup_rule", "deduction_date_rule", "cross_day_attribution",
        }:
            continue
        yield key, label


def draft_changes(baseline: Mapping[str, Any], payload: Mapping[str, Any], *, include_previous: bool) -> list[dict]:
    """Do not serialize a raw baseline or expose earlier values to restricted readers."""
    changes = []
    for key, label in revision_fields(payload):
        previous, current = baseline.get(key), payload.get(key)
        if previous == current:
            continue
        change = dict(field=key, label=label, draft=current)
        if include_previous:
            change["previous"] = previous
        changes.append(change)
    return changes
