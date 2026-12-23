"""Owner and data-policy scoped plans. Readers never receive connection settings or SQL."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select, update

from app.api import deps
from app.chat.metric_choice import with_workspace_names
from app.db.base import utcnow
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatch
from app.db.models_plans import AttributionPlan, PlanRevision
from app.monitoring.plan_engine import validate_plan
from app.monitoring.watch_access import source_access, visible_watch_ids


def owner():
    principal = deps.current_principal()
    if principal.mode == "off":
        return "local"
    if not principal.at_least("builder") or not principal.username or principal.via == "key":
        raise HTTPException(403, "请使用有搭建权限的个人账号管理归因方案。")
    return f"{principal.mode}:{principal.user_id or principal.username}"


def available():
    return (select(SemanticMetric, DataSource)
            .join(DataSource, SemanticMetric.source_id == DataSource.id)
            .where(SemanticMetric.status == "enabled", DataSource.enabled.is_(True),
                   SemanticMetric.default_time_grain.in_(("day", "week", "month")),
                   SemanticMetric.date_column != "")
            .execution_options(populate_existing=True))


def describe(m):
    return dict(key=m.key, edition=m.version, name=m.name, source_id=m.source_id, unit=m.unit, grain=m.default_time_grain,
                description=m.description[:600], dimensions=[
                    {"key": d["key"], "label": d.get("label") or d["key"]}
                    for d in m.dimensions if d.get("key") and not d.get("contribution_only")])


async def display_metrics(session, authorized):
    """Resolve names only for the builder's already-authorized metrics, outside plan execution."""
    rows = list({m.key: m for m in authorized}.values())
    metrics = await with_workspace_names(session, rows, {m.source_id for m in rows})
    return {m.key: m for m in metrics}


async def catalog(session):
    owner()
    rows = await session.scalars(available().order_by(SemanticMetric.name))
    metrics = [describe(m) for m in (await display_metrics(session, rows)).values()]
    ids = await visible_watch_ids(session, deps.current_principal())
    watches = [dict(id=w.id, name=w.name, metric_key=w.metric_key, version=w.active_version or w.latest_version,
                    revision=w.revision) for w in await session.scalars(select(MetricWatch).where(
                        MetricWatch.id.in_(ids), MetricWatch.state != "archived", MetricWatch.latest_version > 0))]
    return dict(metrics=metrics, watches=watches)


async def metric_source(session, key, *, definition_ref=None):
    owner()
    selected = None
    if definition_ref is not None:
        # The definition directory itself loads plan references.
        from app.monitoring.watch_definition import watch_definition

        selected = await watch_definition(session, definition_ref, key=key)
    row = (await session.execute(available().where(SemanticMetric.key == key))).first()
    if not row:
        raise HTTPException(404, "指标不可用，请确认已启用且配置了日、周或月统计。")
    if selected and row[0].version != selected["edition"]:
        raise HTTPException(409, "指标口径已更新，请重新选择后再维护归因方案。")
    return row


async def fetch(session, plan_id, expected=None, *, definition_ref=None):
    plan = await session.scalar(select(AttributionPlan).where(
        AttributionPlan.id == plan_id, AttributionPlan.owner == owner()).execution_options(populate_existing=True))
    if plan:
        metric, source = await metric_source(session, plan.metric_key, definition_ref=definition_ref)
        if metric.id == plan.metric_id and source_access(source, deps.current_principal()) == plan.access:
            if expected is not None and plan.revision != expected:
                raise conflict()
            return plan, metric
    raise HTTPException(404, "方案不存在或当前无权访问。")


def conflict():
    return HTTPException(409, "方案已更新，请刷新核对后再操作。")


def revision(plan, action):
    return PlanRevision(plan_id=plan.id, revision=plan.revision, draft=plan.draft, action=action, actor=owner())


async def change(session, plan, expected, action, **changes):
    result = await session.execute(update(AttributionPlan).where(
        AttributionPlan.id == plan.id, AttributionPlan.revision == expected, AttributionPlan.owner == owner()
    ).values(revision=expected + 1, updated_at=utcnow(), **changes).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise conflict()
    await session.refresh(plan)
    session.add(revision(plan, action))


def summary(plan, metric):
    return dict(id=plan.id, metric_key=metric.key, metric_name=metric.name, revision=plan.revision,
                draft=plan.draft, active_version=plan.active_version, versions=[], runs=[], feedback=[],
                bindings=[], issues=[], created_at=plan.created_at, updated_at=plan.updated_at)


async def all_plans(session):
    query = (available().add_columns(AttributionPlan)
             .join(AttributionPlan, AttributionPlan.metric_id == SemanticMetric.id)
             .where(AttributionPlan.owner == owner(), AttributionPlan.metric_key == SemanticMetric.key)
             .order_by(AttributionPlan.updated_at.desc()))
    rows = [(m, p) for m, s, p in await session.execute(query)
            if p.access == source_access(s, deps.current_principal())]
    display = await display_metrics(session, (m for m, _ in rows))
    return [summary(p, display[m.key]) for m, p in rows]


async def detail(session, plan_id):
    from app.monitoring.plan_execution import history
    from app.monitoring.plan_feedback import history as feedback_history
    from app.monitoring.plan_impact import drift
    from app.monitoring.plan_versions import versions

    plan, metric = await fetch(session, plan_id)
    display = await display_metrics(session, [metric])
    result = summary(plan, display[metric.key])
    result.update(await versions(session, plan_id))
    result["active_issues"] = await drift(session, plan, metric)
    result["runs"] = await history(session, plan, metric)
    result["feedback"] = await feedback_history(session, plan_id)
    result["issues"] = await validate_plan(session, metric_key=metric.key, draft=plan.draft,
                                           principal=deps.current_principal())
    return result
