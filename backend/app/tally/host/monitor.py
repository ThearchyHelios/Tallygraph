"""Calendar-bound monitoring. Queries, comparison and attribution use the same services as interactive work."""
from __future__ import annotations

import asyncio
import logging
import operator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, reset_principal, set_principal
from app.cluster import fence
from app.cluster.mutex import lock
from app.db.base import SessionLocal, new_id, utcnow
from app.db.models_tally import TallyAction, TallyEvent, TallyWatch, TallyWindow

from ..contracts import Contract, Json, Label, Member, Period, Refusal, digest, exact, number, require
from ..tse.request import Request
from ..tse.calendar import cut
from ..tsm.binding import Calendar
from ..tsm.evaluation import delta_unit
from . import actions, records, service
from .access import authorize, event, identity, resolve_person
from .cutover import enforce_release_cutover

log = logging.getLogger(__name__)


class Rule(Contract):
    name: Label
    request: Request
    measure: Literal["value", "delta", "rate", "mix", "entry"] = "value"
    comparison: Literal["lt", "le", "gt", "ge"] = "lt"
    threshold: Member
    every_days: int = Field(default=1, ge=1, le=366)
    late_minutes: int = Field(default=0, ge=0, le=10080)
    windows: int = Field(default=1, ge=1, le=366)


class Registration(Contract):
    rule: Rule
    approval_id: Member
    key: Member
    replaces: Member | None = None


class Control(Contract):
    revision: int = Field(ge=1)
    command: Literal["pause", "resume", "stop", "retry", "skip"]
    reason: Label


class Handling(Contract):
    action: Literal["acknowledged", "resolved", "dismissed", "open"]
    reason: Label


def request_at(rule: Rule, position: int) -> Request:
    step = timedelta(days=position * rule.every_days)

    def slide(period: Period) -> Json:
        return {"start": period.start + step, "end": period.end + step}

    q = rule.request
    data = q.wire()
    try:
        data["period"] = slide(q.period)
        if q.reference and q.reference.period:
            data["reference"]["period"] = slide(q.reference.period)
        return Request.model_validate(data)
    except (ValueError, OverflowError):
        raise Refusal("schedule_range", "监控超出可用日期范围。") from None


def due(rule: Rule, cal: Calendar, position: int) -> datetime:
    return cut(request_at(rule, position).period.end, cal).astimezone(UTC) + timedelta(minutes=rule.late_minutes)


def permission(plan: service.Planned) -> str:
    info = plan.choice
    return digest([plan.plan["context"], info["key"], info["queries"],
                   {sid: v["domain"] for sid, v in info["source"]["vector"].items()}])


async def preview(s: AsyncSession, p: Principal, rule: Rule) -> Json:
    await enforce_release_cutover(s, p, rule.request.release_id, surface="monitoring_watch", purpose="monitor")
    return await _preview(s, p, rule)


async def _preview(s: AsyncSession, p: Principal, rule: Rule) -> Json:
    require(p.via != "key", "session_required", "监控须由工作区用户本人确认。", status=403)
    number(rule.threshold)
    q = rule.request
    require(not q.as_of or rule.windows == 1, "fixed_knowledge", "固定知识时点只能核查一个窗口。")
    if q.reference:
        require(q.reference.kind == "actual" or rule.windows == 1, "fixed_reference",
                "指定批准目标或基线只适用原期间。请单独授权其他窗口。")
        if q.reference.period:
            require(q.reference.period.end <= q.period.end, "future_reference", "监控不能使用未来的实际参照。")
    require(rule.measure == "value" or q.reference, "reference_required", "差额及贡献监控需要明确的参照。")
    require(rule.measure in ("value", "delta") or "C06" in q.operations,
            "basis_required", "组内、结构与进退监控须将比率贡献设为必需项。")
    plan = await service.prepare(s, p, q, purpose="monitor")
    require(not plan.choice["missing"], "missing_operation", "本次计划无法覆盖全部必需项，请调整后重新确认。")
    cal = plan.release.d.binding.calendar
    m = plan.release.d.model
    if rule.windows > 1:
        last = request_at(rule, rule.windows - 1)
        last_plan = await service.prepare(s, p, last, purpose="monitor")
        require(not last_plan.choice["missing"] and permission(last_plan) == permission(plan),
                "schedule_drift", "末期所需的发布、授权或取数路径与首期不一致。")
    unit = ("%" if m.format == "percent" else m.unit) if rule.measure == "value" else delta_unit(m)
    info = {"path": plan.choice["key"], "permission": permission(plan), "unit": unit,
            "first_at": due(rule, cal, 0).isoformat(), "last_at": due(rule, cal, rule.windows - 1).isoformat(),
            "windows": rule.windows, "total_queries": plan.choice["queries"] * rule.windows,
            "total_rows_limit": q.row_budget * rule.windows, "timeout_s": q.timeout_s,
            "generation": plan.release.head.generation, "plan_id": plan.plan["plan_id"]}
    return {**info, "approval_id": digest([rule.wire(), info, identity(p)])}


async def owned(s: AsyncSession, p: Principal, uid: str) -> TallyWatch:
    row = await s.get(TallyWatch, uid, populate_existing=True)
    require(p.via != "key" and row and row.owner == identity(p), "unknown_watch", "监控不存在或无权访问。", status=404)
    return row


def progress(row: TallyWatch) -> Json:
    return {"id": row.id, "revision": row.revision, "status": row.status, "next_at": row.next_at.isoformat()
            if row.status in ("active", "paused", "blocked") else None, "position": row.last_result.get("position", 0)}


async def register(s: AsyncSession, p: Principal, q: Registration) -> Json:
    uid = actions.dedupe(p, "watch", q.key)[:32]
    release_id = q.rule.request.release_id
    route = await enforce_release_cutover(s, p, release_id, surface="monitoring_watch", purpose="monitor")
    async with lock("tally-watch:" + (q.replaces or uid)), (
        lock("tally-watch-route:" + release_id) if route else nullcontext()
    ):
        existing = await s.get(TallyWatch, uid)
        if existing:
            require(existing.owner == identity(p) and existing.spec["intent"] == digest(q.wire()),
                    "key_conflict", "登记标识已用于其他监控。", status=409)
            return progress(existing)
        if route:
            # Keep exact-key retries idempotent, but prevent another key from dispatching the same windows.
            watches = await s.scalars(select(TallyWatch).where(
                TallyWatch.release_id == release_id, TallyWatch.owner == identity(p),
                TallyWatch.status.in_(("active", "paused", "blocked"))))
            target = q.rule.model_dump(mode="json", exclude={"name"})
            for watch in watches:
                if watch.id != q.replaces and {k: v for k, v in watch.spec["rule"].items() if k != "name"} == target:
                    raise Refusal("duplicate_watch", "同一监控规则已登记。", status=409, fallback_blocked=True)
        approved = await _preview(s, p, q.rule)
        require(approved["approval_id"] == q.approval_id, "stale_plan", "监控范围或数据已变化，请重新确认。", status=409)
        if q.replaces:
            prior = await owned(s, p, q.replaces)
            old = Rule.model_validate(prior.spec["rule"])
            pos = prior.last_result.get("position", 0)
            first = q.rule.request.period
            require(prior.status == "paused" and pos < old.windows and first == request_at(old, pos).period,
                    "handoff", "请先暂停旧监控，并从首个未执行的业务窗口开始。")
            require(not await window_at(s, prior), "unsettled", "旧监控存在未清算窗口，无法交接。")
            before = await authorize(s, p, prior.release_id, historical=True)
            after = await authorize(s, p, q.rule.request.release_id, purpose="monitor")
            require(before.row.family == after.row.family, "wrong_family", "交接不能更换指标身份。")
            prior.status, prior.revision = "replaced", prior.revision + 1
            s.add(event(p, prior.id, "handoff", successor=uid, position=pos, first=first.wire()))
        spec = {"rule": q.rule.wire(), "approved": approved, "replaces": q.replaces, "intent": digest(q.wire()),
                "mode": p.mode}
        row = TallyWatch(id=uid, release_id=q.rule.request.release_id, owner=identity(p), spec=spec, revision=1,
                         status="active", next_at=datetime.fromisoformat(approved["first_at"]), last_result={})
        from .learn_registration import edge
        edge(s, "release", row.release_id, "watch", uid)
        s.add_all([row, event(p, uid, "watch_approved", revision=1, spec=digest(spec), approval=q.approval_id)])
        await s.commit()
        return progress(row)


async def window_at(s: AsyncSession, row: TallyWatch) -> TallyWindow | None:
    return await s.scalar(select(TallyWindow).where(TallyWindow.watch_id == row.id,
                          TallyWindow.position == row.last_result.get("position", 0)).execution_options(populate_existing=True))


def decision(rule: Rule, graph: dict, result: str, unit: str, percent: bool) -> Json:
    body = graph[result].body
    analysis = body["analysis"]
    if rule.measure == "value":
        point = graph[body["endpoints"]["target"]].body["endpoint"]
        reading = number(point["parent"]["value"]) * (100 if percent else 1)
        op = "C01"
    elif rule.measure == "delta":
        require(analysis["comparison"], "no_comparison", "本期不能建立比较，未判为正常。")
        reading, op = number(analysis["comparison"]["value"]), "C04"
    else:
        view = analysis["views"].get("C06")
        require(view, "absent_basis", "本期未通过比率贡献核对，未判为正常。")
        reading, op = number(view["totals"][rule.measure]), "C06"
    triggered = getattr(operator, rule.comparison)(reading, number(rule.threshold))
    return {"measure": rule.measure, "unit": unit, "value": exact(reading), "threshold": rule.threshold,
            "comparison": rule.comparison, "triggered": triggered, "missing": analysis["missing"],
            "claim": next(c["id"] for c in analysis["claims"] if c["kind"] == op), "operation": op}


def advance(row: TallyWatch, window: TallyWindow, rule: Rule, calendar: Calendar) -> None:
    pos = window.position + 1
    row.last_result = {"position": pos, "window": window.id}
    if pos >= rule.windows:
        row.status = "complete"
    else:
        row.next_at = due(rule, calendar, pos)
        row.status = "active"
    row.revision += 1


async def claim_window(s: AsyncSession, uid: str, revision: int, now: datetime) -> tuple | None:
    async with lock("tally-watch:" + uid):
        row = await s.get(TallyWatch, uid, populate_existing=True)
        if not row or row.status != "active" or row.revision != revision or row.next_at > now:
            return None
        rule = Rule.model_validate(row.spec["rule"])
        pos = row.last_result.get("position", 0)
        item = await window_at(s, row)
        if item and item.state == "running" and item.expires_at > now:
            return None
        if not item:
            q = request_at(rule, pos)
            item = TallyWindow(id=new_id(), watch_id=uid, position=pos, revision=revision, state="new",
                               period=q.period.wire(), request=q.wire(), plan_id="", attempt=1,
                               action_key=f"watch/{uid}/{pos}/1")
            s.add(item)
        require(item.state in ("new", "running", "retry"), "window_conflict", "窗口已有结论。", status=409)
        item.state, item.lease, item.revision = "running", new_id(), row.revision
        item.expires_at = utcnow() + timedelta(seconds=rule.request.timeout_s + 150)
        fence.check()
        await s.commit()
        return row, item, rule, item.lease


async def run_one(uid: str, revision: int, *, now: datetime | None = None) -> Json | None:
    async with SessionLocal() as s:
        claimed = await claim_window(s, uid, revision, now or utcnow())
        if not claimed:
            return None
        row, item, rule, token = claimed
        item_id, owner, spec = item.id, row.owner, row.spec
        p = None
        ctx = None
        result = None
        problem = None
        value = {}
        try:
            p = await resolve_person(s, uid=owner)
            require(p.mode == spec["mode"], "auth_mode_changed", "工作区登录方式变化，需重新授权监控。")
            ctx = set_principal(p)
            q = Request.model_validate(item.request)
            approved = spec["approved"]
            route = await enforce_release_cutover(s, p, row.release_id, surface="monitoring_watch", purpose="monitor")
            if not route and q.release_id != row.release_id:
                route = await enforce_release_cutover(s, p, q.release_id, surface="monitoring_watch", purpose="monitor")
            if route:
                info = {key: value for key, value in approved.items() if key != "approval_id"}
                require(q.release_id == row.release_id and q == request_at(rule, item.position)
                        and approved["approval_id"] == digest([rule.wire(), info, identity(p)]),
                        "scope_changed", "监控窗口与批准范围不一致。", status=409, fallback_blocked=True)
            if not item.plan_id:
                planned = await service.prepare(s, p, q, purpose="monitor")
                require(permission(planned) == approved["permission"] and not planned.choice["missing"],
                        "scope_changed", "监控批准的范围、版本、取数路径或授权已变化。")
                item.plan_id = planned.plan["plan_id"]
                fence.check()
                await s.commit()
            # If a process died after committing but before recording the signal, use
            # the exact reserved key + intent to retrieve the original, even after refresh.
            origin = {"kind": "monitor", "watch": uid, "window": item_id, "position": item.position,
                      "attempt": item.attempt, "approval": approved["approval_id"]}
            result = await service.execute(s, p, q, plan_id=item.plan_id, key=item.action_key,
                                           purpose="monitor", origin=origin)
            graph = await records.load(s, p, result)
            require(not await records.notices(s, graph), "result_changed", "原始结果已变更，未触发监控。")
            rel = await authorize(s, p, q.release_id, purpose="monitor")
            require(approved["generation"] == rel.head.generation, "approval_changed", "监控启用配置已改变。")
            value = decision(rule, graph, result, approved["unit"], rel.d.model.format == "percent")
        except Refusal as exc:
            problem = {k: v for k, v in exc.wire().items() if k in ("code", "message", "action_id", "fallback_blocked")}
        except Exception:
            log.exception("monitor window %s blocked", item_id)
            problem = {"code": "dispatch_unknown", "message": "待核对执行记录，已暂停后续窗口。"}
        finally:
            if ctx is not None:
                reset_principal(ctx)
        await s.rollback()
        async with lock("tally-watch:" + uid):
            fence.check()
            row = await s.get(TallyWatch, uid, populate_existing=True)
            item = await s.get(TallyWindow, item_id, populate_existing=True)
            require(row and row.revision == revision and row.status == "active" and item and item.lease == token
                    and item.state == "running" and item.expires_at > utcnow(),
                    "window_lease_lost", "执行权已变更，旧窗口回调无效。", status=409)
            item.record_id = result
            if problem:
                item.state, item.decision, row.status = "blocked", problem, "blocked"
                row.revision += 1
            else:
                item.state, item.decision = "complete", value
                item.handling = "open" if value["triggered"] else "none"
                advance(row, item, rule, rel.d.binding.calendar)
            if p:
                s.add(event(p, item.id, "signal" if item.handling == "open" else "window_" + item.state,
                            record=result, watch=uid, decision=digest(item.decision), attempt=item.attempt))
            await s.commit()
            return progress(row)


async def control(s: AsyncSession, p: Principal, uid: str, q: Control) -> Json:
    async with lock("tally-watch:" + uid):
        row = await owned(s, p, uid)
        require(q.revision == row.revision, "watch_changed", "监控已更新，请刷新。", status=409)
        item = await window_at(s, row)
        if item and item.state == "running":
            raise Refusal("window_active", "本窗口正在执行或等待清算。", status=409)
        allowed = {"pause": {"active"}, "resume": {"paused"}, "stop": {"paused", "active", "blocked"},
                   "skip": {"blocked"}, "retry": {"blocked"}}
        require(row.status in allowed[q.command], "bad_transition", "监控状态已变更。", status=409)
        if q.command in ("resume", "skip", "retry"):
            rel = await authorize(s, p, row.release_id, purpose="monitor")
            require(row.spec["approved"]["generation"] == rel.head.generation,
                    "watch_reapproval", "发布配置已变化，请停止旧监控后重新登记。")
        if item and item.state == "blocked":
            prior = await s.scalar(select(TallyAction).where(
                TallyAction.dedupe == actions.dedupe(p, "monitor", item.action_key)))
            require(not prior or prior.state in {"failed", "abandoned", "committed"}, "needs_reconciliation",
                    "执行状态未确认，请先核销原动作。", status=409, action_id=prior.id if prior else None)
        if q.command in ("retry", "skip"):
            require(item and item.state == "blocked", "window_missing", "缺少待处理窗口。")
            s.add(event(p, item.id, q.command, q.reason, record=item.record_id, issue=item.decision,
                        previous_key=item.action_key, attempt=item.attempt, plan=item.plan_id))
            if q.command == "retry":
                require(not prior or prior.state != "committed" or item.record_id,
                        "committed_window", "动作已有原件，请先恢复原件的读取权限。")
                item.attempt += 1
                item.action_key = f"watch/{uid}/{item.position}/{item.attempt}"
                item.state, item.plan_id, item.record_id, item.decision = "retry", "", None, {}
                row.status = "active"
            else:
                item.state = "skipped"
                advance(row, item, Rule.model_validate(row.spec["rule"]), rel.d.binding.calendar)
        else:
            row.status = {"pause": "paused", "resume": "active", "stop": "stopped"}[q.command]
        if q.command != "skip":
            row.revision += 1
        s.add(event(p, uid, "watch_" + q.command, q.reason, revision=row.revision))
        await s.commit()
        return progress(row)


async def handle(s: AsyncSession, p: Principal, uid: str, q: Handling) -> Json:
    async with lock("tally-signal:" + uid):
        item = await s.get(TallyWindow, uid)
        require(item and item.record_id and item.handling != "none", "no_signal", "未找到对应信号。", status=404)
        await owned(s, p, item.watch_id)
        await records.load(s, p, item.record_id)
        require(item.handling != q.action, "handled", "信号已经处于所选状态。", status=409)
        s.add(event(p, uid, "signal_" + q.action, q.reason, previous=item.handling))
        item.handling = q.action
        await s.commit()
        return {"id": uid, "handling": item.handling}


async def list_watches(s: AsyncSession, p: Principal, uid: str | None = None) -> list[Json]:
    require(p.via != "key", "session_required", "监控需要工作区登录。", status=403)
    rows = [await owned(s, p, uid)] if uid else await s.scalars(select(TallyWatch).where(
        TallyWatch.owner == identity(p)).order_by(TallyWatch.updated_at.desc()).limit(100))
    output = []
    for row in rows:
        info = progress(row)
        try:
            await authorize(s, p, row.release_id, historical=True, purpose="monitor")
            info.update(rule=row.spec["rule"], approved=row.spec["approved"], replaces=row.spec["replaces"])
        except Refusal:
            output.append({**info, "unavailable": True})
            continue
        items = await s.scalars(select(TallyWindow).where(TallyWindow.watch_id == row.id)
                                .order_by(TallyWindow.position.desc()).limit(366 if uid else 1))
        history = []
        for item in items:
            entry = {"id": item.id, "position": item.position, "state": item.state,
                     "attempt": item.attempt, "handling": item.handling}
            if item.record_id:
                try:
                    graph = await records.load(s, p, item.record_id)
                    entry["updated"] = any(n["kind"] != "reviewed" for n in await records.notices(s, graph))
                except Refusal:
                    history.append({**entry, "unavailable": True})
                    continue
            entry.update(period=item.period, decision=item.decision, record_id=item.record_id)
            if uid:
                events = await s.scalars(select(TallyEvent).where(TallyEvent.subject_id == item.id)
                                         .order_by(TallyEvent.created_at))
                entry["events"] = [{"kind": e.kind, "reason": e.reason, "at": e.created_at.isoformat()} for e in events]
            history.append(entry)
        output.append({**info, "windows": history})
    return output


async def run_due(now: datetime | None = None) -> None:
    from app.cluster import leading

    try:
        fence.bind()
        clock = now or utcnow()
        await actions.maintenance(clock)
        async with SessionLocal() as s:
            due_rows = (await s.execute(select(TallyWatch.id, TallyWatch.revision).where(
                TallyWatch.status == "active", TallyWatch.next_at <= clock)
                .order_by(TallyWatch.next_at).limit(12))).all()
        for uid, rev in due_rows:
            if not leading():
                break
            try:
                await run_one(uid, rev, now=clock)
            except Exception:
                log.exception("monitor %s could not finish", uid)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("TallyGraph scheduler pass failed")
