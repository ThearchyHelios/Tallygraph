"""Independent Metric Incident Lifecycle & Append-Only Audit Timeline (`episodes.py`).

Manages `metric_incidents` and `metric_incident_events`:
- Aggregates consecutive same-direction anomalies on the same `(watch_id, scope_hash, direction)`
  into a SINGLE incident episode (`episode_key` unique).
- Strictly decouples `metric_recovered` (指标是否恢复) from `resolution_state` (现场根因是否确认/驳回).
- Supports these lifecycle states:
  `detected`, `ongoing`, `escalated`, `pending_review`, `confirmed`, `rejected`,
  `recovered`, `reopened`, `closed`, `retracted` (data correction).
- All state-changing human actions enforce optimistic CAS (`expected_revision` -> 409) and
  append-only idempotent events (`UniqueConstraint(incident_id, request_id)`).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import desc, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import new_id, utcnow
from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
)
from app.db.portable import insert_ignore
from app.monitoring.incident_status import (
    active_condition,
    followup_condition,
    is_active,
    needs_followup,
    needs_review,
)
from app.monitoring.policy import RuleEvalResult
from app.monitoring.store import MonitoringConflictError, MonitoringValidationError


def _severity_rank(sev: str) -> int:
    return {"info": 0, "warning": 1, "high": 2, "critical": 3}.get(str(sev or "warning"), 1)


def allowed_actions_for_incident(inc: MetricIncident) -> list[str]:
    if inc.state in ("retracted", "rejected"):
        return []
    if inc.state == "closed":
        return ["reopen"]
    acts = ["ack", "confirm", "reject", "resolve", "close"]
    if inc.state in ("recovered", "confirmed") or inc.resolution_state in ("confirmed", "rejected", "inconclusive"):
        acts.append("reopen")
    return acts


def serialize_incident_event(ev: MetricIncidentEvent) -> dict[str, Any]:
    return {
        "id": ev.id,
        "incident_id": ev.incident_id,
        "request_id": ev.request_id,
        "action": ev.action,
        "from_state": ev.from_state,
        "to_state": ev.to_state,
        "actor": ev.actor,
        "reason": ev.reason,
        "evidence_refs": list(ev.evidence_refs or []),
        "observation_id": ev.observation_id,
        "diagnosis_run_id": ev.diagnosis_run_id,
        "notify_dedupe_key": ev.notify_dedupe_key,
        "meta": dict(ev.meta or {}),
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
    }


def serialize_incident(
    inc: MetricIncident,
    *,
    events: Sequence[MetricIncidentEvent] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": inc.id,
        "episode_key": inc.episode_key,
        "watch_id": inc.watch_id,
        "watch_version": inc.watch_version,
        "metric_key": inc.metric_key,
        "scope_hash": inc.scope_hash,
        "scope_label": inc.scope_label,
        "direction": inc.direction,
        "state": inc.state,
        "resolution_state": inc.resolution_state,
        "metric_recovered": bool(inc.metric_recovered),
        "is_active": is_active(inc),
        "needs_review": needs_review(inc),
        "needs_followup": needs_followup(inc),
        "recovered_at": inc.recovered_at.isoformat() if inc.recovered_at else None,
        "severity": inc.severity,
        "first_observation_id": inc.first_observation_id,
        "latest_observation_id": inc.latest_observation_id,
        "first_period": inc.first_period,
        "latest_period": inc.latest_period,
        "peak_delta": inc.peak_delta,
        "latest_delta": inc.latest_delta,
        "consecutive_periods": inc.consecutive_periods,
        "occurrence_count": inc.occurrence_count,
        "latest_diagnosis_run_id": inc.latest_diagnosis_run_id,
        "summary_title": inc.summary_title,
        "summary_fact_card": dict(inc.summary_fact_card or {}),
        "investigation_summary": dict(inc.investigation_summary or {}),
        "revision": inc.revision,
        "allowed_actions": allowed_actions_for_incident(inc),
        "opened_at": inc.opened_at.isoformat() if inc.opened_at else None,
        "last_seen_at": inc.last_seen_at.isoformat() if inc.last_seen_at else None,
        "closed_at": inc.closed_at.isoformat() if inc.closed_at else None,
    }
    if events is not None:
        out["timeline"] = [serialize_incident_event(e) for e in events]
    return out


async def append_incident_event(
    session: AsyncSession,
    *,
    incident_id: str,
    request_id: str,
    action: str,
    from_state: str,
    to_state: str,
    actor: str,
    reason: str = "",
    evidence_refs: Sequence[str] = (),
    observation_id: str | None = None,
    diagnosis_run_id: str | None = None,
    notify_dedupe_key: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> bool:
    """Append an idempotent audit event (`UniqueConstraint(incident_id, request_id)`). Returns True if inserted."""
    stmt = (
        insert_ignore(session, MetricIncidentEvent.__table__)
        .values(
            id=new_id(),
            incident_id=incident_id,
            request_id=request_id[:128],
            action=action[:32],
            from_state=from_state[:24],
            to_state=to_state[:24],
            actor=actor[:120],
            reason=reason,
            evidence_refs=list(evidence_refs),
            observation_id=observation_id,
            diagnosis_run_id=diagnosis_run_id,
            notify_dedupe_key=notify_dedupe_key[:160] if notify_dedupe_key else None,
            meta=dict(meta or {}),
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["incident_id", "request_id"])
    )
    res = await session.execute(stmt)
    return res.rowcount == 1


async def find_open_incident(
    session: AsyncSession,
    *,
    watch_id: str,
    scope_hash: str,
    direction: str,
    version: int,
) -> MetricIncident | None:
    return (
        await session.execute(
            select(MetricIncident)
            .where(
                MetricIncident.watch_id == watch_id,
                MetricIncident.watch_version == version,
                MetricIncident.scope_hash == scope_hash,
                MetricIncident.direction == direction,
                active_condition(),
            )
            .order_by(desc(MetricIncident.last_seen_at))
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def record_breach_on_incident(
    session: AsyncSession,
    *,
    watch: MetricWatch,
    ver: MetricWatchVersion,
    obs: MetricObservation,
    eval_res: RuleEvalResult,
    scope_label: str = "",
    actor: str = "monitoring_worker",
) -> tuple[MetricIncident, bool]:
    """Open or update the active incident episode for a breached observation. Returns `(incident, is_new)`."""
    now = utcnow()
    direction = eval_res.direction
    delta_v = eval_res.delta_vs_expected

    existing = await find_open_incident(
        session,
        watch_id=watch.id,
        version=obs.version,
        scope_hash=obs.scope_hash,
        direction=direction,
    )
    if existing is not None:
        old_state = existing.state
        out_of_order = obs.period_end <= existing.latest_period
        # Determine escalation (severity increase OR worsening delta by >= 20% beyond previous peak)
        worsened = False
        if _severity_rank(eval_res.severity) > _severity_rank(existing.severity):
            worsened = True
        elif delta_v is not None and existing.peak_delta is not None and abs(delta_v) >= abs(existing.peak_delta) * 1.2 + 0.5:
            worsened = True

        new_state = "escalated" if worsened else ("ongoing" if old_state == "detected" else old_state)
        new_sev = eval_res.severity if _severity_rank(eval_res.severity) >= _severity_rank(existing.severity) else existing.severity
        new_peak = delta_v if (existing.peak_delta is None or (delta_v is not None and abs(delta_v) > abs(existing.peak_delta))) else existing.peak_delta

        existing.state = new_state
        existing.severity = new_sev
        existing.latest_observation_id = obs.id
        existing.latest_period = max(existing.latest_period or "", obs.period_end)
        existing.latest_delta = delta_v
        existing.peak_delta = new_peak
        existing.consecutive_periods = max(existing.consecutive_periods, eval_res.consecutive_breach_count)
        existing.occurrence_count = int(existing.occurrence_count or 1) + 1
        existing.metric_recovered = False
        existing.last_seen_at = now
        existing.revision = int(existing.revision or 1) + 1
        existing.updated_at = now

        action = "escalated" if worsened else "continued"
        await append_incident_event(
            session,
            incident_id=existing.id,
            request_id=f"obs:{obs.id}:{action}",
            action=action,
            from_state=old_state,
            to_state=new_state,
            actor=actor,
            reason="; ".join(eval_res.reasons) or f"统计期 {obs.period_end} 持续异常",
            observation_id=obs.id,
            meta={"period": obs.period_end, "delta_vs_expected": delta_v, "severity": new_sev},
        )
        if out_of_order:
            await _project_incident(session, existing, obs)
        await session.flush()
        return existing, False

    # Check if there is a recently recovered (unclosed) incident we should reopen if configured
    reopen_target = (
        await session.execute(
            select(MetricIncident)
            .where(
                MetricIncident.watch_id == watch.id,
                MetricIncident.watch_version == ver.version,
                MetricIncident.scope_hash == obs.scope_hash,
                MetricIncident.latest_period < obs.period_end,
                MetricIncident.direction == direction,
                MetricIncident.state == "recovered",
                MetricIncident.resolution_state == "unverified",
            )
            .order_by(desc(MetricIncident.last_seen_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    if reopen_target is not None and bool((ver.rule_config or {}).get("reopen_unverified_on_recurrence", False)):
        old_state = reopen_target.state
        reopen_target.state = "reopened"
        reopen_target.metric_recovered = False
        reopen_target.latest_observation_id = obs.id
        reopen_target.latest_period = obs.period_end
        reopen_target.latest_delta = delta_v
        reopen_target.occurrence_count = int(reopen_target.occurrence_count or 1) + 1
        reopen_target.last_seen_at = now
        reopen_target.revision = int(reopen_target.revision or 1) + 1
        reopen_target.updated_at = now
        await append_incident_event(
            session,
            incident_id=reopen_target.id,
            request_id=f"obs:{obs.id}:reopen",
            action="reopen",
            from_state=old_state,
            to_state="reopened",
            actor=actor,
            reason=f"统计期 {obs.period_end} 再次触发异常，自动重新打开未复核事件",
            observation_id=obs.id,
        )
        await session.flush()
        return reopen_target, False

    # Open a new episode with unique episode_key
    ep_key = f"{watch.id}:{obs.scope_hash[:12]}:{direction}:{obs.period_end}"
    # Guard against colliding episode_key if an earlier closed episode started on same period
    dup = (
        await session.execute(select(MetricIncident).where(MetricIncident.episode_key == ep_key))
    ).scalar_one_or_none()
    if dup is not None:
        ep_key = f"{ep_key}:{obs.id[:6]}"

    inc = MetricIncident(
        id=new_id(),
        episode_key=ep_key,
        watch_id=watch.id,
        watch_version=ver.version,
        metric_key=ver.metric_key,
        scope_hash=obs.scope_hash,
        scope_label=scope_label or "全量口径",
        direction=direction,
        state="detected",
        resolution_state="unverified",
        metric_recovered=False,
        severity=eval_res.severity,
        first_observation_id=obs.id,
        latest_observation_id=obs.id,
        first_period=obs.period_end,
        latest_period=obs.period_end,
        peak_delta=delta_v,
        latest_delta=delta_v,
        consecutive_periods=eval_res.consecutive_breach_count,
        occurrence_count=1,
        summary_title=f"{watch.name}（{scope_label or '全量'}）{obs.period_end} 异常",
        opened_at=now,
        last_seen_at=now,
        revision=1,
    )
    session.add(inc)
    await session.flush()
    await append_incident_event(
        session,
        incident_id=inc.id,
        request_id=f"obs:{obs.id}:opened",
        action="opened",
        from_state="",
        to_state="detected",
        actor=actor,
        reason="; ".join(eval_res.reasons) or f"首次在 {obs.period_end} 触发异常",
        observation_id=obs.id,
        meta={"period": obs.period_end, "delta_vs_expected": delta_v, "severity": eval_res.severity},
    )
    return inc, True


async def attach_diagnosis_to_incident(
    session: AsyncSession,
    *,
    incident: MetricIncident,
    obs: MetricObservation,
    diagnosis_report: Mapping[str, Any],
    actor: str = "monitoring_worker",
) -> MetricIncident:
    """Attach a sealed diagnosis run to the incident and advance to `pending_review` if still detected."""
    old_state = incident.state
    run_id = str(diagnosis_report.get("diagnosis_run_id") or "")
    if diagnosis_report.get("status") == "budget_limited":
        action, message = "budget_limited", "诊断预算不足，取证未完成，调整预算后可重新诊断。"
    elif diagnosis_report.get("status") == "blocked_by_data_quality":
        action, message = "quality_blocked", "诊断前复核发现数据质量或口径问题，归因已停止。请核对原检查并补齐数据。"
    else:
        action, message = "diagnosed", f"已完成自主归因诊断（Run {run_id[:8]}），等待业务人员人工复核。"
    new_state = "pending_review" if action == "diagnosed" and old_state in ("detected", "ongoing", "reopened") else old_state
    incident.latest_diagnosis_run_id = run_id or incident.latest_diagnosis_run_id
    incident.summary_fact_card = dict(diagnosis_report.get("fact_card") or {})
    if isinstance(diagnosis_report.get("investigation"), Mapping):
        inv_copy = dict(diagnosis_report["investigation"])
        inv_copy.pop("additional_breakdowns", None)
        feedback = (incident.investigation_summary or {}).get("human_feedback")
        if feedback:
            inv_copy["human_feedback"] = feedback
        incident.investigation_summary = inv_copy
    incident.state = new_state
    incident.revision = int(incident.revision or 1) + 1
    incident.updated_at = utcnow()

    await append_incident_event(
        session,
        incident_id=incident.id,
        request_id=f"diag:{obs.id}:{run_id[:12]}",
        action=action,
        from_state=old_state,
        to_state=new_state,
        actor=actor,
        reason=message,
        evidence_refs=list(diagnosis_report.get("evidence_refs") or [])[:12],
        observation_id=obs.id,
        diagnosis_run_id=run_id or None,
        meta={
            "verdict": diagnosis_report.get("verdict"),
            "trust_level": diagnosis_report.get("trust_level"),
        },
    )
    await session.flush()
    return incident


async def record_recovery_on_incident(
    session: AsyncSession,
    *,
    watch: MetricWatch,
    obs: MetricObservation,
    eval_res: RuleEvalResult,
    actor: str = "monitoring_worker",
) -> MetricIncident | None:
    """Mark an open incident's metric as recovered WITHOUT overwriting `resolution_state`."""
    inc = await find_open_incident(
        session,
        watch_id=watch.id,
        version=obs.version,
        scope_hash=obs.scope_hash,
        direction=eval_res.direction,
    )
    if inc is None:
        return None
    now = utcnow()
    old_state = inc.state
    inc.metric_recovered = True
    inc.recovered_at = now
    inc.state = "recovered"
    inc.latest_observation_id = obs.id
    inc.latest_period = max(inc.latest_period or "", obs.period_end)
    inc.latest_delta = eval_res.delta_vs_expected
    inc.last_seen_at = now
    inc.revision = int(inc.revision or 1) + 1
    inc.updated_at = now

    await append_incident_event(
        session,
        incident_id=inc.id,
        request_id=f"obs:{obs.id}:recovered",
        action="recovered",
        from_state=old_state,
        to_state="recovered",
        actor=actor,
        reason=(
            f"统计期 {obs.period_end} 连续 {eval_res.consecutive_recover_count} 期回到恢复区间内，指标已恢复；"
            f"根因复核状态仍独立保持为「{inc.resolution_state}」。"
        ),
        observation_id=obs.id,
        meta={"period": obs.period_end, "resolution_state": inc.resolution_state},
    )
    await session.flush()
    return inc


async def incident_for_observation(
    session: AsyncSession, obs: MetricObservation
) -> MetricIncident | None:
    """Use the actual episode link, even for an interior day or a delayed diagnosis."""
    linked = select(MetricIncidentEvent.incident_id).where(MetricIncidentEvent.observation_id == obs.id)
    return await session.scalar(
        select(MetricIncident)
        .where(
            MetricIncident.watch_id == obs.watch_id,
            MetricIncident.watch_version == obs.version,
            MetricIncident.scope_hash == obs.scope_hash,
            MetricIncident.state != "retracted",
            or_(
                MetricIncident.first_observation_id == obs.id,
                MetricIncident.latest_observation_id == obs.id,
                MetricIncident.id.in_(linked),
            ),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _project_incident(
    session: AsyncSession, incident: MetricIncident, replacement: MetricObservation
) -> None:
    """Project the current episode from effective periods, never from revision count.

    Membership comes from the append-only timeline, not an unbounded date range:
    two episodes of the same metric can share a date across revisions. The
    reviewer decision is historical and never rewritten by a data correction.
    """
    linked = select(MetricIncidentEvent.observation_id).where(
        MetricIncidentEvent.incident_id == incident.id,
        MetricIncidentEvent.observation_id.is_not(None),
    )
    effective = list(await session.scalars(
        select(MetricObservation)
        .where(
            MetricObservation.watch_id == incident.watch_id,
            MetricObservation.version == incident.watch_version,
            MetricObservation.scope_hash == incident.scope_hash,
            MetricObservation.id.in_(linked),
            MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False),
            MetricObservation.gate_status.in_(("breached", "recovered")),
        )
        .order_by(MetricObservation.period_end, MetricObservation.observed_at)
    ))
    breaches = [o for o in effective if o.breached]
    incident.occurrence_count = len({o.period_end for o in breaches})
    incident.consecutive_periods = max((o.consecutive_breach_count for o in breaches), default=0)
    incident.peak_delta = max(
        (o.delta_vs_expected for o in breaches if o.delta_vs_expected is not None),
        key=abs, default=None,
    )
    latest = effective[-1] if breaches else replacement
    incident.latest_observation_id = latest.id
    incident.latest_period = latest.period_end
    incident.latest_delta = latest.delta_vs_expected
    latest_run = breaches[-1].diagnosis_run_id if breaches else None
    if incident.latest_diagnosis_run_id != latest_run:
        # Keep a link to an earlier valid diagnosis, but never reuse a fact card
        # or a conclusion belonging to the superseded result.
        incident.latest_diagnosis_run_id = latest_run
        incident.summary_fact_card = {}
        feedback = (incident.investigation_summary or {}).get("human_feedback")
        incident.investigation_summary = {"human_feedback": feedback} if feedback else {}

    if not breaches:
        incident.state = "retracted"
        incident.metric_recovered = False
        incident.recovered_at = None
        incident.summary_title = f"数据修订已撤销 · {incident.summary_title}"[:255]
        return

    first = breaches[0]
    if incident.first_period != first.period_end:
        incident.summary_title = incident.summary_title.replace(incident.first_period, first.period_end)
    incident.first_observation_id = first.id
    incident.first_period = first.period_end
    incident.severity = max(
        (str((o.rule_eval or {}).get("severity") or "warning") for o in breaches),
        key=_severity_rank,
    )
    recovered = latest.gate_status == "recovered"
    incident.metric_recovered = recovered
    incident.recovered_at = (incident.recovered_at or utcnow()) if recovered else None
    if incident.state in ("closed", "rejected"):
        return
    if recovered:
        incident.state = "recovered"
    elif incident.resolution_state == "confirmed":
        incident.state = "confirmed"
    elif incident.severity == "critical":
        incident.state = "escalated"
    elif incident.state in ("recovered", "escalated"):
        incident.state = "pending_review" if latest_run else "detected"


async def record_superseded_on_incident(
    session: AsyncSession,
    *,
    watch_id: str,
    old_obs: MetricObservation,
    new_obs: MetricObservation,
    reason: str,
    actor: str = "monitoring_worker",
) -> MetricIncident | None:
    """Record a correction; an invalidated breach is not a business recovery."""
    if old_obs.watch_id != watch_id or new_obs.watch_id != watch_id:
        raise ValueError("观察和监控任务不一致")
    inc = await incident_for_observation(session, old_obs)
    if inc is None:
        return None
    old_state = inc.state
    await append_incident_event(
        session,
        incident_id=inc.id,
        request_id=f"superseded:{old_obs.id}:{new_obs.id}",
        action="superseded",
        from_state=old_state,
        to_state=old_state,
        actor=actor,
        reason=reason,
        observation_id=new_obs.id,
        meta={"old_observation_id": old_obs.id, "new_observation_id": new_obs.id},
    )
    await _project_incident(session, inc, new_obs)
    inc.revision += 1
    inc.last_seen_at = inc.updated_at = utcnow()
    if inc.state != old_state:
        retracted = inc.state == "retracted"
        await append_incident_event(
            session, incident_id=inc.id, request_id=f"corrected:{new_obs.id}",
            action="retracted" if retracted else "note",
            from_state=old_state, to_state=inc.state, actor=actor,
            reason=(
                "数据修订后无有效异常期，事件已撤销。保留原报告和复核记录，不计为指标恢复。"
                if retracted else "已根据修订后的有效观察更新事件状态，保留历史复核。"
            ),
            observation_id=new_obs.id,
            meta={"occurrence_count": inc.occurrence_count},
        )
    await session.flush()
    return inc


async def apply_incident_action(
    session: AsyncSession,
    *,
    incident_id: str,
    expected_revision: int,
    action: str,
    actor: str,
    reason: str = "",
    evidence_refs: Sequence[str] = (),
    root_cause_note: str = "",
    data_issue_flag: bool = False,
    improvement_action: str = "",
    request_id: str | None = None,
    commit: bool = True,
    mark_inconclusive: bool = False,
) -> dict[str, Any]:
    """Apply a human review/lifecycle action (`ack`, `confirm`, `reject`, `resolve`, `reopen`, `close`) with CAS.

    Structured human feedback (`root_cause_note`, `data_issue_flag`, `improvement_action`) is persisted
    for auditability and evaluation WITHOUT ever auto-mutating production formulas, rules, or model configs.
    """
    inc = await session.get(MetricIncident, incident_id)
    if inc is None:
        raise ValueError(f"找不到异常事件「{incident_id}」")

    if inc.state == "retracted":
        raise MonitoringValidationError(
            "该异常已因数据修订撤销，仅供查阅历史依据", code="incident_retracted"
        )

    act = str(action or "").strip().lower()
    if act not in ("ack", "confirm", "reject", "resolve", "reopen", "close"):
        raise MonitoringValidationError(f"不支持的事件操作「{act}」", code="invalid_incident_action")
    if inc.revision != expected_revision:
        raise MonitoringConflictError(
            "异常事件已被其他操作更新，请刷新修订号后重试",
            code="revision_conflict",
            current_revision=inc.revision,
        )
    if inc.state == "rejected":
        raise MonitoringValidationError("旧版驳回记录仅供查阅，请在当前事件中复核。", code="historical_incident")
    if inc.state == "closed" and act != "reopen":
        raise MonitoringValidationError("该事件已关闭，继续复核前请先重开。", code="incident_closed")

    ev_refs = [str(r).strip() for r in (evidence_refs or []) if str(r).strip()]
    if act == "confirm" and not ev_refs:
        raise MonitoringValidationError(
            "确认异常根因（confirm）必须提供至少一条可追溯证据引用（evidence_refs）",
            code="evidence_required_for_confirm",
        )

    old_state = inc.state
    new_state = old_state
    new_resolution = inc.resolution_state
    closed_at: datetime | None = inc.closed_at

    if act == "ack":
        new_state = "pending_review" if old_state in ("detected", "ongoing", "escalated", "reopened") else old_state
        if mark_inconclusive:
            new_state = "recovered" if inc.metric_recovered else "pending_review"
            new_resolution = "inconclusive"
    elif act == "confirm":
        new_resolution = "confirmed"
        new_state = "confirmed" if not inc.metric_recovered else "recovered"
    elif act == "reject":
        new_resolution = "rejected"
        # A disproved explanation neither ends the episode nor reverses a recovery.
        new_state = "recovered" if inc.metric_recovered else (
            "escalated" if old_state == "escalated" else "pending_review"
        )
    elif act == "resolve":
        if new_resolution == "unverified":
            new_resolution = "inconclusive"
        new_state = "closed"
        closed_at = utcnow()
    elif act == "close":
        new_state = "closed"
        closed_at = utcnow()
    elif act == "reopen":
        if old_state == "closed" and not inc.metric_recovered:
            # Serialize with the worker publishing the next reading in this scope.
            await session.execute(
                update(MetricWatch).where(MetricWatch.id == inc.watch_id)
                .values(updated_at=MetricWatch.updated_at)
                .execution_options(synchronize_session=False)
            )
            other = await find_open_incident(
                session, watch_id=inc.watch_id, version=inc.watch_version,
                scope_hash=inc.scope_hash, direction=inc.direction,
            )
            if other is not None and other.id != incident_id:
                raise MonitoringConflictError(
                    "同一对象已出现新的待跟踪异常，请在当前事件中复核。",
                    code="incident_already_active", current_revision=inc.revision,
                )
        new_state = "recovered" if inc.metric_recovered else "reopened"
        new_resolution = "unverified"
        closed_at = None

    inv_sum = dict(inc.investigation_summary or {})
    feedback_list = list(inv_sum.get("human_feedback") or [])
    if root_cause_note.strip() or improvement_action.strip() or data_issue_flag or reason.strip():
        feedback_list.append({
            "action": act,
            "actor": actor,
            "reason": reason.strip(),
            "root_cause_note": root_cause_note.strip(),
            "data_issue_flag": bool(data_issue_flag),
            "improvement_action": improvement_action.strip(),
            "evidence_refs": ev_refs,
            "recorded_at": utcnow().isoformat(),
        })
        inv_sum["human_feedback"] = feedback_list[-30:]

    res = await session.execute(
        update(MetricIncident)
        .where(MetricIncident.id == incident_id, MetricIncident.revision == expected_revision)
        .values(
            state=new_state,
            resolution_state=new_resolution,
            closed_at=closed_at,
            investigation_summary=inv_sum,
            revision=expected_revision + 1,
            updated_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        await session.rollback()
        fresh = await session.get(MetricIncident, incident_id)
        raise MonitoringConflictError(
            "异常事件已被其他操作更新，请刷新修订号后重试",
            code="revision_conflict",
            current_revision=fresh.revision if fresh else None,
        )

    review_observation = inc.latest_observation_id
    if inc.latest_diagnosis_run_id:
        linked = await session.scalar(select(MetricIncidentEvent.observation_id).where(
            MetricIncidentEvent.incident_id == incident_id, MetricIncidentEvent.action == "diagnosed",
            MetricIncidentEvent.diagnosis_run_id == inc.latest_diagnosis_run_id,
        ).order_by(MetricIncidentEvent.created_at.desc()).limit(1))
        review_observation = linked or review_observation
    req_id = (request_id or "").strip() or f"act:{act}:rev{expected_revision}:{new_id()[:8]}"
    await append_incident_event(
        session,
        incident_id=incident_id,
        request_id=req_id,
        action=act,
        from_state=old_state,
        to_state=new_state,
        actor=actor,
        reason=reason.strip(),
        evidence_refs=ev_refs,
        diagnosis_run_id=inc.latest_diagnosis_run_id,
        observation_id=review_observation,
        meta={
            "incident_revision": expected_revision + 1,
            "resolution_state": new_resolution,
            "metric_recovered": bool(inc.metric_recovered),
            "root_cause_note": root_cause_note.strip(),
            "data_issue_flag": bool(data_issue_flag),
            "improvement_action": improvement_action.strip(),
        },
    )
    if commit:
        await session.commit()
    else:
        # A structured field review and its case draft share one transaction.
        await session.flush()
    session.expire(inc)
    detail = await get_incident_detail(session, incident_id)
    assert detail is not None
    return detail


async def list_incidents(
    session: AsyncSession,
    *,
    watch_id: str | None = None,
    state: str | None = None,
    metric_key: str | None = None,
    severity: str | None = None,
    resolution_state: str | None = None,
    metric_recovered: bool | None = None,
    scope_query: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    owner_filter: str | None = None,
    metric_keys: list[str] | None = None,
    visible_ids: list[str] | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    stmt = select(MetricIncident)
    if visible_ids is not None:
        stmt = stmt.where(MetricIncident.watch_id.in_(visible_ids))
    if metric_keys is not None:
        stmt = stmt.where(MetricIncident.metric_key.in_(metric_keys))
    if owner_filter:
        owned_wids = list(
            (
                await session.execute(
                    select(MetricWatch.id).where(MetricWatch.owner == owner_filter)
                )
            ).scalars().all()
        )
        if not owned_wids:
            return {"items": [], "next_cursor": None, "has_more": False}
        stmt = stmt.where(MetricIncident.watch_id.in_(owned_wids))
    if watch_id:
        stmt = stmt.where(MetricIncident.watch_id == watch_id)
    if state == "needs_followup":
        stmt = stmt.where(followup_condition())
    elif state:
        stmt = stmt.where(MetricIncident.state == state)
    if metric_key:
        stmt = stmt.where(MetricIncident.metric_key == metric_key)
    if severity:
        stmt = stmt.where(MetricIncident.severity == severity)
    if resolution_state:
        stmt = stmt.where(MetricIncident.resolution_state == resolution_state)
    if metric_recovered is not None:
        stmt = stmt.where(MetricIncident.metric_recovered.is_(bool(metric_recovered)))
    if scope_query:
        q_like = f"%{scope_query.strip()}%"
        stmt = stmt.where(
            MetricIncident.scope_label.ilike(q_like) | MetricIncident.summary_title.ilike(q_like)
        )
    if date_from:
        stmt = stmt.where(MetricIncident.latest_period >= date_from.strip()[:10])
    if date_to:
        stmt = stmt.where(MetricIncident.first_period <= date_to.strip()[:10])
    if cursor:
        # Resolve the existing ID cursor only in the caller's visible, filtered results.
        anchor = await session.scalar(
            stmt.with_only_columns(MetricIncident.last_seen_at).where(MetricIncident.id == cursor)
        )
        if anchor is None:
            return {"items": [], "next_cursor": None, "has_more": False}
        stmt = stmt.where(or_(
            MetricIncident.last_seen_at < anchor,
            (MetricIncident.last_seen_at == anchor) & (MetricIncident.id < cursor),
        ))
    stmt = stmt.order_by(desc(MetricIncident.last_seen_at), desc(MetricIncident.id)).limit(max(1, min(limit, 200)) + 1)
    rows = list((await session.execute(stmt)).scalars().all())
    has_more = len(rows) > limit
    items = rows[:limit]

    # Enrich each incident with watch name & latest observation value/trust for the Incident Inbox
    watch_ids = list({i.watch_id for i in items})
    obs_ids = list({i.latest_observation_id for i in items if i.latest_observation_id})
    watch_map: dict[str, MetricWatch] = {}
    obs_map: dict[str, MetricObservation] = {}
    if watch_ids:
        w_rows = (await session.execute(select(MetricWatch).where(MetricWatch.id.in_(watch_ids)))).scalars().all()
        watch_map = {w.id: w for w in w_rows}
    if obs_ids:
        o_rows = (await session.execute(select(MetricObservation).where(MetricObservation.id.in_(obs_ids)))).scalars().all()
        obs_map = {o.id: o for o in o_rows}

    serialized: list[dict[str, Any]] = []
    for inc in items:
        d = serialize_incident(inc)
        w = watch_map.get(inc.watch_id)
        o = obs_map.get(inc.latest_observation_id or "")
        d["watch_name"] = w.name if w else inc.watch_id
        d["watch_owner"] = w.owner if w else ""
        d["latest_metric_value"] = o.metric_value if o else None
        d["latest_expected_value"] = o.expected_value if o else None
        d["unit"] = o.unit if o else ""
        d["trust_level"] = o.trust_level if o else "unverified_observational"
        d["quality_status"] = o.quality_status if o else "passed"
        serialized.append(d)

    return {
        "items": serialized,
        "next_cursor": items[-1].id if has_more and items else None,
        "has_more": has_more,
    }


async def get_incident_detail(session: AsyncSession, incident_id: str) -> dict[str, Any] | None:
    inc = await session.get(MetricIncident, incident_id)
    if inc is None:
        return None
    events = list(
        (
            await session.execute(
                select(MetricIncidentEvent)
                .where(MetricIncidentEvent.incident_id == incident_id)
                .order_by(MetricIncidentEvent.created_at.asc(), MetricIncidentEvent.id.asc())
            )
        ).scalars().all()
    )
    return serialize_incident(inc, events=events)
