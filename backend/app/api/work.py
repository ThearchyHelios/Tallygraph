"""Small, independently retryable queues for the same principal as each destination."""
from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.monitoring_maintenance import maintenance_items
from app.api.monitoring_plans import no_store
from app.api.tasks import principal_of
from app.chat import definition_maintenance, definition_requests
from app.cluster import slots
from app.db.base import get_session
from app.db.models_modeling import ModelingCandidate, ModelingQuestion, ModelingWorkspace
from app.db.models_monitoring import MetricIncident, MetricWatch
from app.modeling.publisher import resolve_modeling_role
from app.monitoring.incident_status import active_condition, followup_condition, needs_review
from app.monitoring.reporting import _current_incidents, _SEV_RANK
from app.monitoring.watch_access import visible_watch_ids
from app.process import tasks
from app.semantics.directory import directory

router = APIRouter(prefix="/api/work", tags=["work"], dependencies=[Depends(no_store)])
Area = Literal["inbox", "incidents", "modeling", "proposals", "requests", "maintenance"]


def _row(title, to, action, *details, priority=False, due=None):
    return dict(title=title, to=to, action=action, detail=" · ".join(str(x) for x in details if x),
                priority=priority, due=due)


def _page(rows, offset, limit, **extra):
    return dict(items=rows[:limit], next_cursor=str(offset + limit) if len(rows) > limit else None, **extra)


async def _modeling(session, role, principal, q, offset, limit):
    ws, question = ModelingWorkspace, ModelingQuestion
    roles = {"business_owner"}
    if role != "business_user":
        roles.add("domain_owner")
    if role == "builder":
        roles.add("tech_builder")
    unresolved = exists().where(question.workspace_id == ws.id, question.status.in_(("open", "deferred", "delegated")))
    mine = unresolved.where(question.assigned_role.in_(roles))
    candidates = exists().where(ModelingCandidate.workspace_id == ws.id,
                                ModelingCandidate.status.not_in(("published", "rejected")))
    # The workspace can still say "awaiting confirmation" after the final answer.
    # Never suggest a trial while its only remaining question belongs to someone else.
    query = select(ws.id, ws.name, mine.label("questions")).where(
        ws.status.in_(("awaiting_confirmation", "verified")),
        or_(mine, ~unresolved & (candidates | (ws.status == "verified"))))
    if role == "business_user":
        query = query.where(ws.owner == principal.username)
    if q:
        query = query.where(ws.name.icontains(q, autoescape=True))
    query = query.order_by(ws.updated_at.desc(), ws.id.desc()).offset(offset).limit(limit + 1)
    rows = []
    for wid, name, questions in await session.execute(query):
        action = "确认业务问题" if questions else "核对试算结果"
        rows.append(_row(name, "/modeling?ws=" + quote(wid, safe="") + "&tab=" + ("questions" if questions else "verify"),
                         action))
    return _page(rows, offset, limit)


async def _incidents(session, principal, q, offset, limit):
    inc, watch = MetricIncident, MetricWatch
    ids = await visible_watch_ids(session, principal)
    visible = (watch.id.in_(ids), watch.state != "archived")
    if not await session.scalar(select(exists().where(*visible))):
        return _page([], offset, limit, no_watches=True)
    query = (_current_incidents(ids).add_columns(watch.name)
             .where(watch.state != "archived", followup_condition()))
    if q:
        query = query.where(or_(*(field.icontains(q, autoescape=True)
                                  for field in (watch.name, inc.summary_title, inc.scope_label))))
    rank = case(_SEV_RANK, value=inc.severity, else_=1)
    magnitude = func.abs(func.coalesce(func.nullif(inc.peak_delta, 0), inc.latest_delta, 0))
    query = query.order_by(None).order_by(active_condition().desc(), rank.desc(), magnitude.desc(),
                                          inc.latest_period.desc(), inc.id.desc())
    rows = [_row(item.summary_title or title, "/monitoring/incidents/" + quote(item.id, safe=""),
                 "复核异常" if needs_review(item) else "跟踪进展", item.latest_period, item.scope_label,
                 "指标已恢复" if item.metric_recovered else "", priority=item.severity in {"critical", "high"})
            for item, title in await session.execute(query.offset(offset).limit(limit + 1))]
    return _page(rows, offset, limit)


async def _definitions(session, area, role, actor, q, offset, limit):
    principal = deps.current_principal()
    if deps.restricted() and not (deps.user_can_chat() or deps.independent_reviewer(principal)):
        raise HTTPException(403, "当前账号未开放指标口径。")
    reader = role == "business_user"
    rows = []
    if area == "proposals":
        entries = await directory(session, [])
        pending = await definition_maintenance.awaiting_review(session, entries)
        for entry in sorted(entries, key=lambda e: (e.name, e.label, e.ref)):
            if entry.ref not in pending:
                continue
            rows.append(_row(entry.name, "/metrics?pending=1&action=maintain&ref=" + entry.ref,
                             "跟踪我的建议" if reader else "审核建议", entry.label, f"版本 {entry.revision[1]}"))
    else:
        result = await definition_requests.handle(session, definition_requests.Request(action="list"), actor)
        operations = {"disable": "停用", "delete": "删除", "restore": "恢复"}
        for item in result["items"]:
            if item["status"] not in definition_requests.OPEN:
                continue
            action = "查看申请" if reader else "审核申请"
            if item["status"] == "approve":
                action = "核对执行条件" if role == "builder" else "跟踪处理"
            if item["stale"]:
                action = "核对口径变化"
            rows.append(_row(operations[item["operation"]] + " · " + item["name"],
                             "/metrics?request=" + quote(item["id"], safe=""), action, item["caption"],
                             "原口径已变化" if item["stale"] else
                             ("待审核" if item["status"] == "submit" else "已通过，待处理"), priority=item["stale"]))
    if q:
        rows = [r for r in rows if q.casefold() in (r["title"] + " " + r["detail"]).casefold()]
    return _page(rows[offset:], offset, limit)


@router.get("/capacity")
async def capacity():
    """Expose aggregate counts to the same roles that can read concurrency settings."""
    deps.ensure_role("builder")
    return await slots.workload_snapshot()


@router.get("/{area}")
async def work(area: Area, q: str = Query("", max_length=200), cursor: str = Query("", max_length=32),
               limit: int = Query(4, ge=1, le=20), x_actor: str | None = Header(default=None),
               session: AsyncSession = Depends(get_session)):
    principal = deps.current_principal()
    role = resolve_modeling_role(principal)
    q = q.strip()
    if area == "maintenance":
        deps.ensure_role("builder")
        watches, next_cursor = await maintenance_items(
            session, principal, cursor=cursor, limit=limit, q=q, issues=True)
        rows = []
        for item in watches:
            wid = quote(item["id"], safe="")
            followup = bool(item["followup_count"])
            target = "/monitoring/incidents?watch_id=" + wid if followup else "/monitoring/watches?edit=" + wid
            if item["state"] == "archived" and not followup:
                target = "/monitoring/maintenance?issues=1"
            reason = ("指标版本已变化" if item["definition_drifted"] else
                      "数据检查未通过" if item["quality_blocked_count"] else
                      "已暂停" if item["state"] == "paused" else "检查运行情况")
            rows.append(_row(item["name"], target, "处理异常" if followup else "核对监控",
                             item["owner"], reason, priority=bool(item["definition_drifted"])))
        return dict(items=rows, next_cursor=next_cursor)
    if cursor and (not cursor.isascii() or not cursor.isdigit() or int(cursor) > 2**31 - 1):
        raise HTTPException(422, "请从工作台重新翻页。")
    offset = int(cursor or "0")
    if area == "inbox":
        items = await tasks.list_tasks(principal_of(x_actor), statuses=["pending"], limit=limit + 1,
                                       text=q, skip=offset, by_due=True)
        return _page([_row(t["title"] or "我的待办", "/apps/inbox/" + quote(t["id"], safe=""), "办理",
                           t["instance_title"] or t["app_name"], due=t["due_at"]) for t in items], offset, limit)
    if area == "modeling":
        return await _modeling(session, role, principal, q, offset, limit)
    if area == "incidents":
        return await _incidents(session, principal, q, offset, limit)
    return await _definitions(session, area, role, deps.actor_of(x_actor), q, offset, limit)
