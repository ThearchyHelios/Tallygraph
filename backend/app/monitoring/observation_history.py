"""Publish current observations while preserving the immutable inputs of old runs.

The original unique key includes input_digest, even for historical observations.
Keep it compatible with existing databases: each stored revision is keyed by its
predecessor and its content. Deduplication compares *content* with the current
revision only. No rewrite of historical digests or SQL migrations is required.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models_monitoring import MetricCascadeProgress, MetricObservation, MetricWatch
from app.monitoring.quality import _canonical_sha256

UNAVAILABLE = ("source_unavailable", "permission_revoked")


@dataclass(frozen=True)
class ObservationRevision:
    row: MetricObservation
    previous: MetricObservation | None
    previous_result: MetricObservation | None
    reused: bool = False


def content_digest(obs: MetricObservation) -> str:
    return str((obs.rule_eval or {}).get("content_digest") or obs.input_digest)


async def lock_watch(session: AsyncSession, watch: MetricWatch) -> None:
    """Serialize short publication transactions on both SQLite and Postgres.

    Do not acquire the database write lock until after the source queries finish.
    A schedule or version change during the query invalidates its result.
    """
    result = await session.execute(
        update(MetricWatch)
        .where(MetricWatch.id == watch.id, MetricWatch.revision == watch.revision)
        .values(updated_at=MetricWatch.updated_at)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ValueError("检查期间监控配置已变化，请用生效版本重新检查")
    await session.refresh(watch)


async def publish_observation(
    session: AsyncSession,
    watch: MetricWatch,
    *,
    now: datetime,
    error: str | None = None,
    **values: Any,
) -> ObservationRevision:
    """Publish under lock. The caller commits the observation and incident together."""
    item = MetricObservation
    key = (
        item.watch_id == watch.id,
        item.version == values["version"],
        item.scope_hash == values["scope_hash"],
        item.period_end == values["period_end"],
        item.is_replay.is_(False),
    )
    newest = select(item).where(*key).order_by(
        item.observed_at.desc(), item.created_at.desc(), item.id.desc()
    ).execution_options(populate_existing=True)
    live = list((await session.scalars(newest.where(item.is_superseded.is_(False)))).all())
    prior = live[0] if live else None
    # Old versions could leave both a failed probe and a success current.
    for stale in live[1:]:
        stale.is_superseded = True
        stale.superseded_reason = "同一统计期存在多条有效记录，本次重查已纠正"
        stale.updated_at = now

    digest = values["input_digest"]
    watch.last_checked_at = now
    watch.last_error = error
    if (
        prior is not None
        and content_digest(prior) == digest
        and prior.expected_value == values.get("expected_value")
        and (prior.rule_eval or {}).get("episode_active", values["rule_eval"].get("episode_active"))
        == values["rule_eval"].get("episode_active")
    ):
        return ObservationRevision(prior, prior, prior, reused=True)

    # In per-object mode a watch-level outage placeholder can be retired without
    # a matching overall row. Link the next probe to it to avoid a historical collision.
    if prior is None and values["gate_status"] in UNAVAILABLE:
        prior = await session.scalar(newest.limit(1))

    previous_result = prior
    if prior is not None and prior.gate_status in UNAVAILABLE:
        previous_result = next((o for o in live[1:] if o.gate_status not in UNAVAILABLE), None)
        last_id = (prior.rule_eval or {}).get("last_result_id")
        if last_id:
            previous_result = await session.scalar(select(item).where(*key, item.id == last_id))

    values["rule_eval"] = dict(values["rule_eval"], content_digest=digest)
    if prior is not None:
        await session.execute(delete(MetricCascadeProgress).where(MetricCascadeProgress.observation_id == prior.id))
        values["supersedes_id"] = prior.id
        values["input_digest"] = _canonical_sha256({"previous": prior.id, "content": digest})
        if not prior.is_superseded:
            prior.is_superseded = True
            prior.superseded_reason = f"由同一统计期的新观察 {values['id'][:8]} 替代"
            prior.updated_at = now
        if previous_result is not None:
            if values["gate_status"] in UNAVAILABLE:
                values["rule_eval"]["last_result_id"] = previous_result.id
            elif (
                prior.gate_status in UNAVAILABLE
                and content_digest(previous_result) == digest
                and previous_result.diagnosis_status == "completed"
                and previous_result.diagnosis_run_id
            ):
                # A transient read failure did not change the underlying business
                # observation. Preserve the already sealed diagnosis, with provenance.
                values["diagnosis_status"] = "completed"
                values["diagnosis_run_id"] = previous_result.diagnosis_run_id
                values["run_id"] = previous_result.run_id
                values["rule_eval"]["diagnosis_source_observation_id"] = (
                    (previous_result.rule_eval or {}).get("diagnosis_source_observation_id") or previous_result.id
                )

    row = item(watch_id=watch.id, **values)
    session.add(row)
    await session.flush()
    return ObservationRevision(row, prior, previous_result)


def later_periods(obs: MetricObservation):
    return (
        select(MetricObservation.period_end)
        .where(
            MetricObservation.watch_id == obs.watch_id,
            MetricObservation.version == obs.version,
            MetricObservation.scope_hash == obs.scope_hash,
            MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False),
        )
        .distinct()
        .order_by(MetricObservation.period_end)
    )


async def checkpoint_cascade(
    session: AsyncSession,
    revision: ObservationRevision,
    *,
    parent: tuple[str, str] | None,
    start: bool,
) -> None:
    """Publish each cursor movement in the transaction that publishes the corresponding period."""
    progress = MetricCascadeProgress
    period = revision.row.period_end
    if parent:
        parent_id, after = parent
        moved = await session.execute(
            update(progress)
            .where(progress.observation_id == parent_id, progress.after_period == after)
            .values(after_period=period, streak_changed=not revision.reused)
        )
        if moved.rowcount != 1:
            await session.rollback()
            raise ValueError("补传重算进度已变化，请重试")
    elif start and not revision.reused:
        later = later_periods(revision.row).where(MetricObservation.period_end > period).limit(1)
        if await session.scalar(later):
            session.add(progress(observation_id=revision.row.id, after_period=period, streak_changed=True))
