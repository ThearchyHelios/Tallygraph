"""Durable, version-scoped consumption of data changes for metric watches.

A TriggerEvent may also feed other schedulers. Never alter its routing state.
A data change is consumed even when it reproduces a prior observation; neither
trigger_ref nor an in-memory cursor is proof of delivery.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta
import logging
from typing import Any

from sqlalchemy import and_, func, or_, select, update

from app.cluster.workloads import admit
from app.db.base import SessionLocal, new_id
from app.db.models_monitoring import MetricEventReceipt as Receipt, MetricWatch, MetricWatchVersion
from app.db.models_triggers import TriggerEvent
from app.db.portable import insert_ignore, json_flag

logger = logging.getLogger(__name__)
_PAGE_SIZE = 100
_LEASE = timedelta(seconds=120)


def _pending_events(now: datetime):
    """Filter subscribed sources and consumed events *before* limiting the page.

    Take one per version before any version gets its second. Rotate priority
    by oldest claim when the number of active subscriptions exceeds a page.
    The customary 24-hour starting window must not slide past a backlog.
    """
    v, w, e = MetricWatchVersion, MetricWatch, TriggerEvent
    history = (
        select(
            Receipt.watch_version_id,
            func.min(Receipt.covered_since).label("since"),
            func.max(Receipt.claimed_at).label("last_claim"),
            func.count().label("deliveries"),
        )
        .group_by(Receipt.watch_version_id)
        .subquery()
    )
    position = func.row_number().over(partition_by=v.id, order_by=(e.occurred_at, e.id))
    return (
        select(v.id, v.watch_id, v.version, e.id, e.event, e.payload)
        .select_from(v)
        .join(w, and_(w.id == v.watch_id, w.active_version == v.version))
        .join(e, e.subject_id == v.source_id)
        .outerjoin(history, history.c.watch_version_id == v.id)
        .outerjoin(Receipt, and_(Receipt.watch_version_id == v.id, Receipt.event_id == e.id))
        .where(
            w.state.in_(("active", "shadow")),
            json_flag(v.schedule_config, "on_data_update"),
            e.event.in_(("table.version", "source.changed")),
            e.occurred_at <= now,
            or_(
                e.occurred_at >= now - timedelta(hours=24),
                e.occurred_at >= v.created_at,
                e.occurred_at >= history.c.since,
            ),
            or_(Receipt.event_id.is_(None), Receipt.lease_until <= now),
        )
        .order_by(
            position,
            history.c.last_claim.asc().nulls_first(),
            history.c.deliveries,
            e.occurred_at,
            e.id,
            v.id,
        )
        .limit(_PAGE_SIZE)
    )


async def _claim(version_id: str, event_ids: list[str], now: datetime, token: str) -> set[str]:
    """One atomic upsert per group. Completed receipts have a NULL lease."""
    lease = {"state": "claimed", "token": token, "claimed_at": now, "lease_until": now + _LEASE}
    records = [
        dict(lease, watch_version_id=version_id, event_id=eid, covered_since=now - timedelta(hours=24))
        for eid in sorted(event_ids)
    ]
    async with SessionLocal() as session:
        claimed = await session.scalars(
            insert_ignore(session, Receipt.__table__)
            .values(records)
            .on_conflict_do_update(
                index_elements=["watch_version_id", "event_id"],
                set_=lease,
                where=Receipt.lease_until <= now,
            )
            .returning(Receipt.event_id)
        )
        ids = set(claimed)
        await session.commit()
        return ids


def _period(payload: Any) -> str | None:
    raw = payload.get("period_end") if isinstance(payload, Mapping) else None
    if not raw:
        return None  # use the watch's latest settled period
    try:
        return date.fromisoformat(str(raw).strip()[:10]).isoformat()
    except ValueError:
        return ""  # invalid input must not fall through to a different period


async def consume_data_events(
    now: datetime, run_check: Callable[..., Awaitable[dict[str, Any]]],
) -> list[str]:
    async with SessionLocal() as session:
        pending = (await session.execute(_pending_events(now))).all()

    # The check reads the current source, not a snapshot embedded in an
    # individual event. Coalesce duplicate notices for the same target period.
    groups: dict[tuple[str, str, int, str | None], dict[str, str]] = {}
    for vid, wid, version, eid, kind, payload in pending:
        groups.setdefault((vid, wid, version, _period(payload)), {})[eid] = kind

    handled: list[str] = []
    for (vid, wid, version, period), events in groups.items():
        async with admit("check", wait=False) as ready:
            if not ready:
                break
            token = new_id()
            try:
                owned = await _claim(vid, list(events), now, token)
                if not owned:
                    continue
                async with SessionLocal() as session:
                    if period != "":
                        eid = next(eid for eid in events if eid in owned)
                        await asyncio.wait_for(
                            run_check(
                                session,
                                watch_id=wid,
                                _expected_version=version,
                                target_period=period,
                                trigger_kind="data_event",
                                trigger_ref=f"{events[eid]}:{eid}",
                                as_of_dt=now,
                                run_diagnosis_inline=False,
                            ),
                            timeout=45.0,
                        )
                    finished = await session.scalars(
                        update(Receipt)
                        .where(
                            Receipt.watch_version_id == vid,
                            Receipt.event_id.in_(owned),
                            Receipt.token == token,
                            Receipt.state == "claimed",
                        )
                        .values(state="completed" if period != "" else "invalid", lease_until=None)
                        .returning(Receipt.event_id)
                    )
                    completed = set(finished)
                    await session.commit()
                    if period != "":
                        handled.extend(f"event:{wid}:{eid[:6]}" for eid in events if eid in completed)
            except Exception:  # noqa: BLE001 - lease expiry retries only this group
                logger.exception("指标监控任务 %s 数据更新触发检查失败，租约到期后重试", wid)
    return handled
