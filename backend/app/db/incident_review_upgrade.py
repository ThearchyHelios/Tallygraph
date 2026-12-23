"""Restore only unambiguous episodes dropped by the old reject action."""
from __future__ import annotations

from sqlalchemy import Connection, or_, select

from app.db.base import utcnow
from app.db.models_monitoring import MetricIncident, MetricIncidentEvent, MetricObservation


def restore_rejected_incidents(conn: Connection, columns: dict[str, set[str]]) -> None:
    incident = MetricIncident.__table__
    observation = MetricObservation.__table__
    event = MetricIncidentEvent.__table__
    if any(not set(t.c.keys()) <= columns.get(t.name, set()) for t in (incident, observation, event)):
        return
    i, o = incident.c, observation.c
    candidates = conn.execute(select(
        i.id, i.watch_id, i.watch_version, i.scope_hash, i.direction,
        i.revision, i.latest_period, i.metric_recovered,
    ).where(
        i.state == "rejected", i.resolution_state == "rejected", i.closed_at.is_(None),
    )).all()
    for old in candidates:
        changes = {}
        if not old.metric_recovered:
            # Another incident may already own the continuation. Never merge
            # audit trails or revive an older episode alongside a live one.
            sibling = conn.scalar(select(i.id).where(
                i.watch_id == old.watch_id, i.watch_version == old.watch_version,
                i.scope_hash == old.scope_hash, i.direction == old.direction,
                i.id != old.id, i.state != "retracted",
                or_(i.latest_period >= old.latest_period,
                    (i.metric_recovered.is_(False) & i.state.not_in(("closed", "recovered", "rejected")))),
            ).limit(1))
            if sibling is not None:
                continue
            # The old worker still recorded a recovery reading, but could no
            # longer link it to a "rejected" episode. Only use effective data.
            recovery = conn.execute(select(
                o.id, o.period_end, o.observed_at, o.delta_vs_expected, o.rule_eval,
            ).where(
                o.watch_id == old.watch_id, o.version == old.watch_version,
                o.scope_hash == old.scope_hash, o.period_end > old.latest_period,
                o.is_superseded.is_(False), o.is_replay.is_(False), o.gate_status == "recovered",
            ).order_by(o.period_end).limit(1)).first()
            if recovery and (recovery.rule_eval or {}).get("direction") == old.direction:
                changes.update(
                    metric_recovered=True, recovered_at=recovery.observed_at,
                    latest_period=recovery.period_end, latest_observation_id=recovery.id,
                    latest_delta=recovery.delta_vs_expected, last_seen_at=recovery.observed_at,
                )
        recovered = old.metric_recovered or changes.get("metric_recovered", False)
        state = "recovered" if recovered else "pending_review"
        updated = conn.execute(incident.update().where(
            i.id == old.id, i.revision == old.revision, i.state == "rejected",
        ).values(**changes, state=state, revision=old.revision + 1, updated_at=utcnow()))
        if updated.rowcount == 1:
            conn.execute(event.insert().values(
                incident_id=old.id, actor="monitoring_upgrade", action="note",
                request_id=f"upgrade:reject-verdict:{old.revision}",
                from_state="rejected", to_state=state,
                reason="保留原解释驳回记录，按有效读数恢复事件状态。",
                observation_id=changes.get("latest_observation_id"),
                meta={"resolution_state": "rejected", "metric_recovered": recovered},
            ))
