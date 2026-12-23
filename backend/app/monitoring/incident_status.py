"""The same episode, review and follow-up boundaries for queries and loaded rows."""
from __future__ import annotations

from sqlalchemy import and_, or_

from app.db.models_monitoring import MetricIncident

# Only legacy historical rows can still have state="rejected". Current
# rejections are verdicts and leave the episode pending until recovery/closure.
OPEN_INCIDENT_STATES = ("detected", "ongoing", "escalated", "pending_review", "reopened")
_ACTIVE = (*OPEN_INCIDENT_STATES, "confirmed")
_REVIEWABLE = (*_ACTIVE, "recovered")
_PENDING = ("unverified", "inconclusive", "rejected")


def is_active(inc: MetricIncident) -> bool:
    """A new breach or a recovery can be attached to this episode."""
    return inc.state in _ACTIVE and not inc.metric_recovered


def active_condition(incident=MetricIncident):
    return and_(incident.state.in_(_ACTIVE), incident.metric_recovered.is_(False))


def needs_review(inc: MetricIncident) -> bool:
    """The metric can recover before anyone has established the cause."""
    return inc.state in _REVIEWABLE and inc.resolution_state in _PENDING


def review_condition(incident=MetricIncident):
    return and_(incident.state.in_(_REVIEWABLE), incident.resolution_state.in_(_PENDING))


def needs_followup(inc: MetricIncident) -> bool:
    return is_active(inc) or needs_review(inc)


def followup_condition(incident=MetricIncident):
    return or_(active_condition(incident), review_condition(incident))
