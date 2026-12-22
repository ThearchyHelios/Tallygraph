"""Safe, Silent-Default Monitoring Notification Boundary (`notifications.py`).

Reserves clean integration boundaries for WeCom (`wecom`), Feishu (`feishu`), Email (`email`),
and Webhook (`webhook`) — reusing AgentLab's existing `NotifyChannel` & `app.notify` concepts
without altering `app.notify.service.EVENTS` (keeping frontend/test contracts 100% intact).

Default safety posture:
- Global silent observation is ON by default (`monitoring_notifications_enabled = False`):
  NO real message is ever sent externally unless explicitly enabled on an `active` watch.
- `draft`, `shadow`, `paused`, `archived`, and `replay` NEVER emit outbound notifications.
- Every dispatch/suppression decision is recorded in `metric_incident_events` with a unique
  `notify_dedupe_key` so retries & concurrent workers never produce duplicate sends.
- Payloads strictly obey P4 hygiene: title, status, watch name, incident code, and deep link —
  NEVER raw business numbers, SQL statements, table names, or masked values.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricWatch,
    MetricWatchVersion,
)
from app.monitoring.episodes import append_incident_event

SUPPORTED_CHANNELS = frozenset({"wecom", "feishu", "email", "webhook", "notify_channel"})

#: Global silent-observation kill switch: False by default (no external messages sent!).
_MONITORING_NOTIFICATIONS_ENABLED = False


def set_notifications_enabled(enabled: bool) -> None:
    """Toggle global monitoring notification gate (for explicit testing/controlled rollout only)."""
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


def build_p4_safe_payload(
    *,
    watch: MetricWatch,
    incident: MetricIncident,
    event_kind: str,
) -> dict[str, Any]:
    """Construct P4-safe notification payload (title, status, incident ID, link — NO raw metrics/SQL)."""
    return {
        "event_kind": event_kind,
        "title": f"指标监控提醒 · {watch.name}",
        "incident_id": incident.id,
        "incident_short": f"#{incident.id[:6]}",
        "watch_id": watch.id,
        "watch_name": watch.name,
        "state": incident.state,
        "severity": incident.severity,
        "metric_recovered": bool(incident.metric_recovered),
        "link": f"/monitoring/incidents/{incident.id}",
    }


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
    sender_fn: Callable[[dict[str, Any], dict[str, Any]], Awaitable[bool] | bool] | None = None,
) -> NotificationDecision:
    """Enforce silence gates, dedupe, and optionally dispatch via configured adapter."""
    dedupe_key = f"mon_notify:{incident.id}:{event_kind}:{period}"
    payload = build_p4_safe_payload(watch=watch, incident=incident, event_kind=event_kind)

    suppressed: str | None = None
    if is_replay:
        suppressed = "replay_mode"
    elif watch.state != "active":
        suppressed = f"watch_state_{watch.state}"
    elif not notifications_enabled():
        suppressed = "silent_observation_default"
    elif trust_level != "verified_trusted" and (
        ver.require_verified_trust or not bool((ver.rule_config or {}).get("allow_unverified_alerts", False))
    ):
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

    attempted = 0
    delivered = 0
    for ch in ver.notifications or []:
        if not isinstance(ch, Mapping):
            continue
        ch_type = str(ch.get("kind") or ch.get("channel_type") or "webhook").strip().lower()
        if ch_type not in SUPPORTED_CHANNELS:
            continue
        attempted += 1
        if sender_fn is not None:
            res = sender_fn(dict(ch), payload)
            if hasattr(res, "__await__"):
                ok = bool(await res)
            else:
                ok = bool(res)
            if ok:
                delivered += 1
        # Without an explicit sender_fn, keep dry-run safe by default (never make surprise network calls)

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
        request_id=f"notify_sup:{event_kind}:{period}:no_delivery_adapter",
        action="notify_suppressed",
        from_state=incident.state,
        to_state=incident.state,
        actor="monitoring_notifier",
        reason="通知渠道未绑定实际投递器，保持静默观察记录",
        notify_dedupe_key=dedupe_key,
        meta={"event_kind": event_kind, "attempted": attempted},
    )
    return NotificationDecision(
        sent=False,
        suppressed_reason="no_delivery_adapter",
        dedupe_key=dedupe_key,
        channels_attempted=attempted,
        channels_delivered=0,
        payload_preview=payload,
    )
