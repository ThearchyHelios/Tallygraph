"""Navigation from a metric to its visible dependants. Never add these links to answers."""
from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.data.metric_governance import MetricConsumers, collect_watch_references, metric_consumers
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.monitoring import plan_store
from app.monitoring.watch_access import visible_watch_ids
from app.semantics.directory import Entry


async def _visible_watches(session: AsyncSession, refs: MetricConsumers, key: str) -> list[dict]:
    if not refs.watches:
        return []
    ids = await visible_watch_ids(session, deps.current_principal(), candidate_ids=list(refs.watches))
    if not ids:
        return []
    w, v = MetricWatch, MetricWatchVersion
    query = select(w.id, w.name, w.state, w.metric_key, v.metric_key, v.metric_version).outerjoin(
        v, and_(v.watch_id == w.id, v.version == w.active_version)
    ).where(w.id.in_(ids), w.state != "archived").order_by(w.updated_at.desc(), w.id)
    return [dict(id=wid, name=name, state=state, draft=draft == key,
                 active_edition=edition if active == key else None)
            for wid, name, state, draft, active, edition in await session.execute(query)
            if draft == key or active == key]


async def directory_details(session: AsyncSession, selected: Sequence[Entry], scope: Sequence[Entry]) -> list[dict]:
    """Only resolve destinations after checking the exact definitions and source scope."""
    rows = [entry.metric for entry in selected if entry.metric]
    restricted = deps.restricted()
    if restricted:
        # A reader can follow their own watches but must never get global dependency counts.
        usage = {metric.key: MetricConsumers(None) for metric in rows}
        if usage:
            await collect_watch_references(session, usage)
    else:
        usage = await metric_consumers(session, rows)
    principal = deps.current_principal()
    personal = not restricted and (principal.mode == "off" or (principal.username and principal.via != "key"))
    visible_plans = (await plan_store.all_plans(session)
                     if personal and any(refs.plans for refs in usage.values()) else [])
    items = []
    for entry in selected:
        metric = entry.metric
        refs = usage[metric.key] if metric else None
        detail = await entry.detail(session, with_actions=True, usage=refs)
        items.append(detail)
        if not metric or not refs:
            continue
        if personal:
            detail["can_plan"] = bool(detail["can_monitor"] and metric.default_time_grain in ("day", "week", "month"))
        related = await related_links(session, refs, metric.key, scope, visible_plans)
        if related:
            detail["related"] = related
    return items


async def related_links(session, refs, key, scope, visible_plans=None):
    if visible_plans is None:
        principal = deps.current_principal()
        personal = not deps.restricted() and (principal.mode == "off" or (principal.username and principal.via != "key"))
        visible_plans = await plan_store.all_plans(session) if personal and refs.plans else []
    watches = await _visible_watches(session, refs, key)
    plans = [dict(id=p["id"], name=p["draft"]["title"], active_version=p["active_version"])
             for p in visible_plans if p["id"] in refs.plans]
    metrics = [dict(name=d.name, ref=d.ref, edition=d.revision[1], caption=d.label)
               for d in scope if d.metric and d.metric.id in refs.metrics]
    if watches or plans or metrics:
        return dict(watches=watches, plans=plans, metrics=metrics)
    return None
