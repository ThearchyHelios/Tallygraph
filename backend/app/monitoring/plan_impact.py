"""Describe changes without writing to an active plan, monitor or governed metric."""
from sqlalchemy import select

from app.api import deps
from app.semantics.changes import policy
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from app.db.models_plans import PlanVersion, PlanWatch
from app.monitoring import plan_store as store
from app.monitoring.plan_engine import validate_plan
from app.monitoring.plan_execution import fingerprints
from app.monitoring.plan_types import PlanDocument
from app.monitoring.watch_access import visible_watch_ids

_LABELS = {
    "label": "名称", "kind": "分析方式", "parent_id": "上级步骤", "description": "排查说明",
    "metric_key": "分析指标", "operation": "计算方式", "operands": "构成指标", "dimension": "拆分维度",
    "evidence_key": "证据指标", "evidence_direction": "证据方向", "condition": "触发方向",
    "threshold": "触发门槛", "countercheck": "反例核对", "source": "业务依据",
}


def changes(before, after):
    result = []
    for k, name in [("title", "方案名称"), ("objective", "分析目标")]:
        if before[k] != after[k]:
            result.append(f"修改了{name}")
    old = {n["id"]: n for n in before["nodes"]}
    new = {n["id"]: n for n in after["nodes"]}
    if [k for k in old if k in new] != [k for k in new if k in old]:
        result.append("调整了分析步骤的顺序")
    for k, item in old.items():
        if k not in new:
            result.append(f"移除「{item['label']}」")
    for k, item in new.items():
        if k not in old:
            result.append(f"新增「{item['label']}」")
            continue
        fields = [label for field, label in _LABELS.items() if item.get(field) != old[k].get(field)]
        if fields:
            result.append(f"调整「{old[k]['label']}」的{'、'.join(fields)}")
    return result


async def drift(session, plan, metric):
    if plan.active_version:
        current = await session.get(PlanVersion, (plan.id, plan.active_version))
        if current.bindings != await fingerprints(session, metric, current.draft):
            return ["正式版本引用的指标或统计口径已变化。请核对草稿、重新试运行并发布，然后检查监控关联。"]
    return []


async def impact(session, plan_id, request):
    plan, metric = await store.fetch(
        session, plan_id, request.expected_revision, definition_ref=request.definition_ref,
    )
    before = plan.draft
    if plan.active_version:
        before = (await session.get(PlanVersion, (plan_id, plan.active_version))).draft
    after = request.draft.model_dump()
    keys = request.draft.references(metric.key) | PlanDocument.model_validate(before).references(metric.key)
    metrics = await session.execute(store.available().where(
        SemanticMetric.key.in_(keys), SemanticMetric.source_id == metric.source_id,
        SemanticMetric.default_time_grain == metric.default_time_grain).order_by(SemanticMetric.name))
    actor = deps.current_principal()
    names = [m.name for m, _ in metrics]
    watches = []
    warnings = await drift(session, plan, metric)
    allowed = await visible_watch_ids(session, actor)
    for link, watch in await session.execute(select(PlanWatch, MetricWatch).join(MetricWatch).where(
            PlanWatch.plan_id == plan.id, PlanWatch.watch_id.in_(allowed))):
        watches.append(dict(watch_id=link.watch_id, name=watch.name, watch_version=link.watch_version,
                            version=link.version))
        if watch.state == "archived" or link.watch_version != (watch.active_version or watch.latest_version):
            warnings.append(f"「{watch.name}」已归档或更新版本，原关联不会跟随执行。")
    issues = await validate_plan(session, metric_key=metric.key, draft=after, principal=actor)
    kinds = {"nodes"} if before.get("nodes") != after.get("nodes") else {"description"}
    return dict(changes=changes(before, after), issues=issues + warnings, metrics=names, watches=watches,
                change_policy=policy(kinds))
