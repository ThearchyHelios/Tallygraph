"""Business outcome of historical checks, independent of the mode requested."""
from __future__ import annotations

from app.monitoring.evaluator import extract_full_calendar_policy
from app.semantics.evidence import assess
from app.monitoring.subjects import extract_monitoring_target


USABLE = frozenset({"normal", "warning", "breached", "recovered"})


def comparison_basis(version):
    rule = version.rule_config or {}
    return (
        version.metric_key, version.source_id, version.definition_hash, version.scope, version.grain,
        version.timezone, version.calendar_ref, version.calendar_tags, version.reconcile_spec,
        extract_full_calendar_policy(rule, version.baseline_config, calendar_ref=version.calendar_ref),
        rule.get("business_day_cutoff_hour"), rule.get("shift_mode"),
        extract_monitoring_target(rule_config=rule),
    )


def outcome(subjects, *, periods, full, simulated):
    checks = [row for subject in subjects for row in subject["daily_details"]]
    usable = [row for row in checks if row["gate_status"] in USABLE]
    verified = sum(full and row["trust_level"] == "verified_trusted" for row in usable)
    blocked = sum(row["gate_status"] == "data_quality_blocked" for row in checks)
    if not full:
        status, advice = "preview", "快速预览只能筛选阈值，请开启完整核验。"
    elif blocked:
        status, advice = "blocked", "部分数据质量核验未通过，请先核对来源和计算规则。"
    elif not usable:
        status, advice = "insufficient", "没有可判断的记录，请补齐数据或选择有历史基准的周期。"
    elif len(usable) < len(checks):
        status, advice = "partial", "有些周期无法判断，请核对缺失和历史基准，继续静默观察。"
    elif verified != len(checks):
        status, advice = "observed", "当前有观测结果，尚未全部独立复算，建议先静默观察。"
    elif simulated:
        status, advice = "simulation", "临时规则已试算，保存新版本后请重新核验。"
    else:
        status, advice = "verified", "所选范围均已独立核验，可核对触发日期和接收人后决定是否启用。"
    decision = assess("replay", calculated=bool(usable), blocked=bool(blocked),
                      traceable=full and verified == len(checks) and bool(checks),
                      independent=full and verified == len(checks), complete=len(usable) == len(checks),
                      simulated=simulated or not full)
    return dict(assessment=decision, status=status, advice=advice, periods=len(periods), checks=len(checks),
                usable=len(usable), verified=verified, excluded=len(checks) - len(usable),
                coverage=len(usable) / len(checks) if checks else None,
                reconciliations=sum(row["reconciled"] for row in checks))


def differences(before, after):
    result = dict(added=[], removed=[], excluded=[], unchanged=0, comparable=0)
    for old, new in zip(before, after, strict=True):
        if old["scope"] != new["scope"] or old["is_overall"] != new["is_overall"]:
            raise ValueError("两套规则覆盖的对象不同，无法比较。")
        for a, b in zip(old["daily_details"], new["daily_details"], strict=True):
            if a["period"] != b["period"] or a["value"] != b["value"]:
                raise ValueError("两套规则读取的原始值不同，无法比较。")
            point = dict(period=a["period"], subject=old["scope_label"] or "整体",
                         before=a["gate_status"], after=b["gate_status"])
            if a["gate_status"] not in USABLE or b["gate_status"] not in USABLE:
                result["excluded"].append(point)
                continue
            result["comparable"] += 1
            if a["triggered"] == b["triggered"]:
                result["unchanged"] += 1
            else:
                result["added" if b["triggered"] else "removed"].append(point)
    return result
