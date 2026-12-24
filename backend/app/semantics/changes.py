"""Describe effects at the native change boundary, without issuing replacement versions."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from app.api import deps
from app.core.artifact_store import canonical_json, content_hash
from app.data.metric_governance import metric_consumers

# One change may affect more than one independent part of the business definition.
_FIELDS = {
    "owner": {"owner"},
    "guidance": {"definition", "inclusions", "exclusions", "example", "counterexample", "description", "name", "label",
                 "business_summary"},
    "suggestion": {"threshold_hint"},
    "population": {"population", "filter_sql", "valid_filter_sql", "filters", "scope", "applicable_scope"},
    "calculation": {"aggregation", "calc_mode", "sql_expression", "sql_template", "expression", "unit", "reconcile_spec",
                    "capacity_dedup_rule", "metric_kind"},
    "grain": {"grain", "default_time_grain", "dimensions", "split_by"},
    "calendar": {"calendar_ref", "business_settings", "timezone", "date_column", "calendar_tags",
                 "business_day_cutoff_hour", "non_working_days", "non_working_dates", "shift_mode",
                 "cross_day_attribution", "deduction_date_rule"},
    "source": {"source_id", "table_name", "source_binding"},
    "attribution": {"nodes", "links", "relations", "event_bindings"},
}
_NAMES = dict(owner="负责人", guidance="业务说明", suggestion="建议异常阈值", population="计入范围", calculation="计算方式",
              grain="统计粒度或维度", calendar="日期依据或日历", source="数据来源", attribution="归因关系",
              disable="停用", delete="删除", restore="恢复", publication="建模发布")


def policy(fields, *, operation=None, modeling=False):
    kinds = [key for key, names in _FIELDS.items() if names.intersection(fields)]
    if operation:
        kinds.append(operation)
    if not kinds:
        kinds.append("publication" if modeling else "guidance")
    recalculates = bool(set(kinds) - {"owner", "guidance", "suggestion", "disable", "delete", "restore", "attribution"})
    if operation:
        consequence = {
            "delete": "删除会移除原指标，无法从申请恢复。若只是暂时不用，建议先停用。",
            "disable": "停用后不可用于新的取数。保留历史记录，可从本次申请提出恢复。",
            "restore": "恢复后可再次选择该指标。历史结果和已停用的自动任务保持原状。",
        }[operation]
        actions = ["核对关联使用方", "由负责人审核，搭建者执行"]
    elif modeling and set(kinds) <= {"owner", "guidance", "suggestion"}:
        consequence = "本次只调整业务说明、归属或建议值，未修改取数规则。已有提醒仍按原先核准的阈值执行。"
        actions = ["对照原说明核实用途", "如需改变实际提醒，请另行调整监控规则"]
    elif modeling:
        consequence = "发布前原口径继续生效。固定旧版本的使用方需要单独核对，历史结果保留。"
        actions = ["核对变更样本和数据来源", "选择保留原版本或迁移适用的监控", "迁移后回放并确认启用"]
    elif recalculates:
        consequence = "发布后新查询采用新口径。旧监控不能用原版本继续取数，已保存的回答与检查记录保留。"
        actions = ["用独立台账核对原值与新值", "为受影响的监控另存版本并回放", "复核引用此指标的归因方案和其他指标"]
    elif "attribution" in kinds:
        consequence = "影响后续分析的解释路径。原有监控仍引用已绑定的方案版本。"
        actions = ["试运行并检查反例", "发布后按需重新关联监控"]
    else:
        consequence = "仅更新业务说明或归属，不改变取数结果、访问权限或原有提醒。"
        actions = ["核对说明和实际计算是否一致"]
    return dict(kinds=kinds, title="、".join(_NAMES[key] for key in kinds), consequence=consequence,
                actions=actions, recalculates=recalculates)


def publication_policy(candidates, settings):
    fields = set()
    for item in candidates:
        before, after = item.baseline_payload or {}, item.payload or {}
        for old, new in ((before, after), (before.get("technical") or {}, after.get("technical") or {})):
            if isinstance(old, dict) and isinstance(new, dict):
                fields.update(key for key in set(old) | set(new) if old.get(key) != new.get(key))
        if before.get("business_settings") is not None and before.get("business_settings") != settings:
            fields.add("business_settings")
    return policy(fields, modeling=True)


async def dependency_review(session, entry, source_ids) -> tuple[dict[str, Any], str, dict | None]:
    """Keep private identities out of the display, but bind the confirmation to them."""
    from app.semantics.definition_usage import related_links
    from app.semantics.directory import directory, impact

    links = None

    if entry.metric:
        usage = (await metric_consumers(session, [entry.metric]))[entry.metric.key]
        summary = await impact(session, entry, usage=usage)
        evidence = asdict(usage)
        if usage.in_use and not deps.restricted():
            scope = await directory(session, source_ids) if usage.metrics else []
            links = await related_links(session, usage, entry.metric.key, scope)
    else:
        from app.ledger import uses

        if deps.restricted():
            return {"scope": "restricted"}, entry.native_ref, None
        found = await uses.find_uses(session, entry.published[0], only=entry.revision[1])
        totals = uses.summarize(found)
        summary = dict(scope="workflow", **{k: totals[k] for k in ("answers", "schedules", "apps", "truncated")})
        summary["exports"] = await uses.exports_count(session, [use.run_id for use in found.uses])
        evidence = dict(runs=sorted((use.run_id, use.kind, use.schedule_id or "", use.app_id or "")
                                    for use in found.uses), apps=sorted(
            (version, item["app_id"]) for version, apps in found.apps.items() for item in apps))
    return summary, content_hash(canonical_json(evidence)), links
