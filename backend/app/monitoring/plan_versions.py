"""A release is a snapshot. Rollback and watch upgrades are separate, explicit operations."""
from fastapi import HTTPException
from sqlalchemy import select

from app.api import deps
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.db.models_plans import AttributionPlan, PlanRun, PlanVersion, PlanWatch
from app.monitoring import plan_store as store
from app.monitoring.plan_engine import validate_plan
from app.monitoring.plan_execution import digest, fingerprints, history_query
from app.monitoring.plan_worker import watch_owner
from app.monitoring.watch_access import visible_watch


async def ensure_valid(session, metric, draft):
    issues = await validate_plan(session, metric_key=metric.key, draft=draft, principal=deps.current_principal())
    if issues:
        raise HTTPException(422, issues[0])


async def verified_version(session, plan, metric, version):
    release = await session.get(PlanVersion, (plan.id, version))
    if not release:
        raise HTTPException(404, "未找到所选方案版本。")
    if release.bindings != await fingerprints(session, metric, release.draft):
        raise HTTPException(409, "该版本的指标或统计口径发生变化，请重新试运行并发布。")
    await ensure_valid(session, metric, release.draft)
    return release


async def release_plan(session, plan_id, request, rollback=False):
    plan, metric = await store.fetch(session, plan_id, request.expected_revision)
    if rollback:
        if request.version == plan.active_version:
            raise HTTPException(422, "已是当前版本。")
        prior = await verified_version(session, plan, metric, request.version)
        draft, bindings, trial_id = prior.draft, prior.bindings, prior.trial_id
        reason = f"回滚至 v{prior.version}　{request.reason}"
    else:
        draft = plan.draft
        await ensure_valid(session, metric, draft)
        last = await session.scalar(history_query(plan_id).where(PlanRun.version.is_(None)).limit(1))
        bindings = await fingerprints(session, metric, draft)
        if (not last or last.status != "passed" or last.draft_hash != digest(draft)
                or last.bindings != bindings or not all(bindings.values())):
            raise HTTPException(409, "请用已保存的最新草稿完成一次通过的试运行，再发布。")
        if not any(step["status"] in ("verified", "pending") for p in last.pairs for step in p["results"]):
            raise HTTPException(422, "没有触发任何分析步骤，请补充满足条件的对比期间。")
        trial_id, reason = last.id, request.reason
    number = (plan.active_version or 0) + 1
    await store.change(session, plan, request.expected_revision, "rollback" if rollback else "publish",
                       active_version=number, draft=draft)
    session.add(PlanVersion(plan_id=plan_id, version=number, trial_id=trial_id, draft=draft, bindings=bindings,
                            reason=reason, actor=store.owner()))
    await session.commit()
    return await store.detail(session, plan_id)


async def bind(session, plan_id, request):
    plan, metric = await store.fetch(session, plan_id, request.expected_revision)
    current = await session.get(PlanWatch, (plan_id, request.watch_id))
    if request.version is None:
        if not current or current.watch_version != request.watch_version:
            raise store.conflict()
        await store.change(session, plan, request.expected_revision, "unbind")
        await session.delete(current)
    else:
        await verified_version(session, plan, metric, request.version)
        watch = await session.get(MetricWatch, request.watch_id, with_for_update=True)
        if (not watch or watch.metric_key != metric.key or watch.state == "archived"
                or not await visible_watch(session, watch, deps.current_principal())
                or await watch_owner(session, watch) != plan.owner):
            raise HTTPException(422, "请选择由当前身份执行、使用同一指标且未归档的监控。")
        version = await session.scalar(select(MetricWatchVersion).where(
            MetricWatchVersion.watch_id == watch.id, MetricWatchVersion.version == request.watch_version))
        if (not version or version.version != (watch.active_version or watch.latest_version)
                or version.metric_version != metric.version or version.source_id != metric.source_id):
            raise HTTPException(409, "监控或其指标版本已变化，请刷新并重新核对。")
        await store.change(session, plan, request.expected_revision, "bind")
        link = current or PlanWatch(plan_id=plan_id, watch_id=watch.id)
        link.watch_version, link.version = version.version, request.version
        session.add(link)
    await session.commit()
    return await store.detail(session, plan_id)


async def report_plans(session, run_id):
    rows = await session.scalars(select(PlanRun).join(AttributionPlan).where(
        PlanRun.diagnosis_run_id == run_id, AttributionPlan.owner == store.owner()))
    plans = []
    for run in rows:
        try:
            await store.fetch(session, run.plan_id)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            continue
        plans.append(dict(id=run.plan_id, title=run.draft["title"], version=run.version,
                          run_id=run.id, status=run.status))
    return {"plans": plans}


async def versions(session, plan_id):
    releases = await session.scalars(select(PlanVersion).where(
        PlanVersion.plan_id == plan_id).order_by(PlanVersion.version.desc()))
    links = await session.scalars(select(PlanWatch).where(PlanWatch.plan_id == plan_id))
    return dict(versions=[dict(version=v.version, draft=v.draft, created_at=v.created_at,
                               reason=v.reason, trial_id=v.trial_id) for v in releases],
                bindings=[dict(watch_id=b.watch_id, watch_version=b.watch_version, version=b.version) for b in links])
