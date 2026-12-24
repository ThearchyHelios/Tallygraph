"""Dispatch only independently verified changes through explicitly authorized channels."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
)
from app.monitoring.episodes import append_incident_event
from app.monitoring.execution import WatchBindingConflict, bind_watch
from app.notify import monitoring as channels
from app.semantics.evidence import alert_evidence

SUPPORTED_CHANNELS = frozenset({"wecom", "feishu", "email", "webhook", "notify_channel"})

# Explicitly injected test senders never enable the production adapter.
_MONITORING_NOTIFICATIONS_ENABLED = False


def set_notifications_enabled(enabled: bool) -> None:
    """Allow an injected sender for tests. Production authorization is persisted on channels."""
    global _MONITORING_NOTIFICATIONS_ENABLED
    _MONITORING_NOTIFICATIONS_ENABLED = bool(enabled)


def notifications_enabled() -> bool:
    return _MONITORING_NOTIFICATIONS_ENABLED


@dataclass(frozen=True)
class NotificationDecision:
    sent: bool
    suppressed_reason: str | None
    dedupe_key: str
    channels_attempted: int
    channels_delivered: int
    payload_preview: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "suppressed_reason": self.suppressed_reason,
            "dedupe_key": self.dedupe_key,
            "channels_attempted": self.channels_attempted,
            "channels_delivered": self.channels_delivered,
            "payload_preview": dict(self.payload_preview),
        }


def build_notification_payload(
    *,
    watch: MetricWatch,
    incident: MetricIncident,
    event_kind: str,
) -> dict[str, Any]:
    """Construct a notification payload (title, status, incident ID, link — NO raw metrics/SQL)."""
    return {
        "event_kind": event_kind,
        "title": "监控指标已恢复" if event_kind == "incident.recovered" else "监控发现异常，请复核",
        "incident_id": incident.id,
        "incident_short": f"#{incident.id[:6]}",
        "watch_id": watch.id,
        "state": incident.state,
        "severity": incident.severity,
        "metric_recovered": bool(incident.metric_recovered),
        "link": f"/monitoring/incidents/{incident.id}",
    }


async def _recipients(session, watch, ver, incident, event_kind, period, principal):
    from app.monitoring.worker import _resolve_watch_principal

    await session.flush()
    await session.refresh(watch)
    if (watch.state != "active" or watch.active_version != ver.version or ver.watch_id != watch.id
            or incident.watch_id != watch.id or incident.watch_version != ver.version
            or incident.state in {"closed", "rejected"} or incident.latest_period != period):
        return [], "stale_incident"
    obs = await session.get(MetricObservation, incident.latest_observation_id, populate_existing=True)
    if (not obs or obs.is_replay or obs.is_superseded or obs.watch_id != watch.id or obs.version != ver.version
            or obs.period_end != period or obs.trigger_kind in {"gap_backfill", "cascade_reeval"}
            or not alert_evidence(obs.trust_level)["may_alert"]):
        return [], "unverified_observation"
    if not ((event_kind == "incident.recovered" and incident.metric_recovered) or (
            event_kind == "incident.breached" and not incident.metric_recovered and obs.gate_status == "breached")):
        return [], "stale_incident"
    try:
        actor = await _resolve_watch_principal(session, ver)
        channels.require_manager(actor)
        if principal is not None:
            channels.require_manager(principal)
        await bind_watch(session, ver, actor, require_actor=True)
    except (PermissionError, WatchBindingConflict):
        return [], "notification_forbidden"
    current = await channels.selected(session, ver.notifications)
    return current, None if current else "channel_unavailable"


async def evaluate_and_dispatch_notification(
    session: AsyncSession,
    *,
    watch: MetricWatch,
    ver: MetricWatchVersion,
    incident: MetricIncident,
    event_kind: str,
    period: str,
    trust_level: str,
    is_replay: bool = False,
    principal: Any = None,
    sender_fn: Callable[[dict[str, Any], dict[str, Any]], Awaitable[bool] | bool] | None = None,
) -> NotificationDecision:
    """Enforce silence gates, dedupe, and optionally dispatch via configured adapter."""
    dedupe_key = f"mon_notify:{incident.id}:{event_kind}:{period}"
    payload = build_notification_payload(watch=watch, incident=incident, event_kind=event_kind)

    targets = []
    suppressed: str | None = None
    if is_replay:
        suppressed = "replay_mode"
    elif watch.state != "active":
        suppressed = f"watch_state_{watch.state}"
    elif not (notifications_enabled() if sender_fn is not None else channels.managed(ver.notifications)):
        suppressed = "silent_observation_default"
    elif not alert_evidence(trust_level)["may_alert"]:
        suppressed = f"unverified_trust_{trust_level}"
    elif not (ver.notifications or []):
        suppressed = "no_channels_configured"
    else:
        # Deduplication check via append-only incident events
        already = (
            await session.execute(
                select(MetricIncidentEvent.id)
                .where(
                    MetricIncidentEvent.incident_id == incident.id,
                    MetricIncidentEvent.notify_dedupe_key == dedupe_key,
                    MetricIncidentEvent.action == "notify_sent",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if already is not None:
            suppressed = "duplicate_dedupe_key"

    if suppressed is None and sender_fn is None:
        targets, suppressed = await _recipients(session, watch, ver, incident, event_kind, period, principal)
        if targets:
            # A unique incident/request pair arbitrates concurrent workers. Persist
            # the claim before crossing the network, without a writer lock. An
            # interrupted request remains traceable and is never blindly repeated.
            claimed = await append_incident_event(
                session, incident_id=incident.id, request_id=f"notify_dispatch:{event_kind}:{period}",
                action="notify_dispatch", from_state=incident.state, to_state=incident.state,
                actor="monitoring_notifier", reason="开始投递，送达情况请以渠道记录为准。",
                notify_dedupe_key=dedupe_key, meta={"event_kind": event_kind, "attempted": len(targets)},
            )
            if not claimed:
                suppressed = "duplicate_dedupe_key"
            else:
                await session.commit()
                await session.refresh(incident)
                targets, suppressed = await _recipients(session, watch, ver, incident, event_kind, period, principal)

    if suppressed is not None:
        await append_incident_event(
            session,
            incident_id=incident.id,
            request_id=f"notify_sup:{event_kind}:{period}:{suppressed}",
            action="notify_suppressed",
            from_state=incident.state,
            to_state=incident.state,
            actor="monitoring_notifier",
            reason=f"通知已按安全策略静默拦截（原因：{suppressed}）",
            notify_dedupe_key=dedupe_key,
            meta={"event_kind": event_kind, "suppressed_reason": suppressed},
        )
        return NotificationDecision(
            sent=False,
            suppressed_reason=suppressed,
            dedupe_key=dedupe_key,
            channels_attempted=0,
            channels_delivered=0,
            payload_preview=payload,
        )

    attempted = delivered = 0
    if sender_fn is None:
        for index in range(len(targets)):
            if index:
                # An earlier destination can be slow. Never reuse consent (or a
                # watch state) cached before that network call for the next one.
                await session.refresh(incident)
                targets, changed = await _recipients(session, watch, ver, incident, event_kind, period, principal)
                if changed:
                    await append_incident_event(
                        session, incident_id=incident.id, request_id=f"notify_stop:{event_kind}:{period}",
                        action="notify_suppressed", from_state=incident.state, to_state=incident.state,
                        actor="monitoring_notifier", reason="渠道授权或监控状态已变化，已停止剩余投递。",
                        notify_dedupe_key=dedupe_key, meta={"event_kind": event_kind, "suppressed_reason": changed},
                    )
                    break
            attempted += 1
            if await channels.deliver(session, targets[index], incident.id, recovered=event_kind == "incident.recovered"):
                delivered += 1
    else:
        for ch in ver.notifications or []:
            if not isinstance(ch, Mapping):
                continue
            if str(ch.get("kind") or ch.get("channel_type") or "").strip().lower() not in SUPPORTED_CHANNELS:
                continue
            attempted += 1
            res = sender_fn(dict(ch), payload)
            if bool(await res if hasattr(res, "__await__") else res):
                delivered += 1

    if delivered > 0:
        await append_incident_event(
            session,
            incident_id=incident.id,
            request_id=f"notify_sent:{event_kind}:{period}",
            action="notify_sent",
            from_state=incident.state,
            to_state=incident.state,
            actor="monitoring_notifier",
            reason=f"已通过 {delivered}/{attempted} 个通知渠道发送提醒（{event_kind}）",
            notify_dedupe_key=dedupe_key,
            meta={"event_kind": event_kind, "delivered": delivered, "attempted": attempted},
        )
        return NotificationDecision(
            sent=True,
            suppressed_reason=None,
            dedupe_key=dedupe_key,
            channels_attempted=attempted,
            channels_delivered=delivered,
            payload_preview=payload,
        )

    await append_incident_event(
        session,
        incident_id=incident.id,
        request_id=f"notify_failed:{event_kind}:{period}",
        action="notify_failed",
        from_state=incident.state,
        to_state=incident.state,
        actor="monitoring_notifier",
        reason="提醒未送达，请核对通知渠道和最近的投递记录。",
        notify_dedupe_key=dedupe_key,
        meta={"event_kind": event_kind, "attempted": attempted},
    )
    return NotificationDecision(
        sent=False,
        suppressed_reason="delivery_failed",
        dedupe_key=dedupe_key,
        channels_attempted=attempted,
        channels_delivered=0,
        payload_preview=payload,
    )
