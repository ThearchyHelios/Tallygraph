"""Cron coverage for metric watches.

next_check_at is the earliest uncommitted fire. Never infer missing days from
watermarks: manual checks and data events can move them, and a user can pause
a task or switch versions. Source reads happen outside the claim transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.db.base import SessionLocal, utcnow
from app.db.models_monitoring import (
    MetricObservation as Observation,
    MetricSchedulePeriod as Period,
    MetricScheduleProgress as Progress,
    MetricWatch,
    MetricWatchVersion,
)
from app.db.portable import insert_ignore
from app.monitoring.evaluator import extract_full_calendar_policy, is_explicitly_skipped_period
from app.monitoring.store import _compute_next_check_at
from app.monitoring.subjects import canonical_scope_hash, extract_monitoring_target, format_scope_label

MAX_PERIODS = 14
MAX_FAILURES = 3
DETAIL_LIMIT = 30


def settled_period(ver: MetricWatchVersion, at: datetime) -> tuple[str, list[str]]:
    """The previous *business* day may precede a weekend or planned closure."""
    from app.semantics.publication import business_day

    instant = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    local = business_day(int(instant.timestamp() * 1000), timezone=ver.timezone or "Asia/Shanghai",
                         cutoff_hour=int((ver.rule_config or {}).get("business_day_cutoff_hour") or 0))
    if ver.grain == "week":
        return (local - timedelta(days=local.weekday() + 7)).isoformat(), []
    if ver.grain == "month":
        return (local.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"), []
    policy = extract_full_calendar_policy(
        ver.rule_config, ver.baseline_config, calendar_ref=ver.calendar_ref, calendar_tags=ver.calendar_tags,
    )
    skipped = []
    for offset in range(1, 401):
        period = (local - timedelta(days=offset)).isoformat()
        if not is_explicitly_skipped_period(period, grain="day", calendar_tags=ver.calendar_tags, **policy):
            return period, skipped
        skipped.append(period)
    raise ValueError("日历中找不到可检查的业务日")


def next_slot(ver: MetricWatchVersion, due_at: datetime, now: datetime) -> datetime:
    # Collapse missed sub-day fires for the same settlement. Preserve any
    # future intraday recheck, including when cron and metric timezones differ.
    tz = ZoneInfo(ver.timezone or "Asia/Shanghai")
    local = due_at.astimezone(tz)
    if ver.grain == "month":
        tomorrow = (local.date().replace(day=1) + timedelta(days=32)).replace(day=1)
    elif ver.grain == "week":
        tomorrow = local.date() + timedelta(days=7 - local.weekday())
    else:
        tomorrow = local.date() + timedelta(days=1)
    end = datetime.combine(tomorrow, datetime.min.time(), tz).astimezone(timezone.utc) - timedelta(seconds=1)
    upcoming = _compute_next_check_at(
        ver.schedule_config, ver.timezone, now=min(now, end),
        rule_config=ver.rule_config, baseline_config=ver.baseline_config,
        calendar_ref=ver.calendar_ref, calendar_tags=ver.calendar_tags,
    )
    if not upcoming or upcoming <= due_at:
        raise ValueError("无法计算下一次有效排期")
    return upcoming


def due_watches(now: datetime):
    return (
        select(MetricWatch.id, MetricWatch.active_version, MetricWatch.revision, MetricWatch.next_check_at)
        .outerjoin(Progress, Progress.watch_id == MetricWatch.id)
        .where(
            MetricWatch.state.in_(("shadow", "active")), MetricWatch.next_check_at <= now,
            or_(
                Progress.watch_id.is_(None),
                Progress.version != MetricWatch.active_version,
                and_(Progress.attempts < MAX_FAILURES, or_(Progress.lease_until.is_(None), Progress.lease_until <= now)),
            ),
        )
        .order_by(MetricWatch.next_check_at, MetricWatch.id)
        .limit(25)
    )


@dataclass(frozen=True)
class ScheduleClaim:
    watch_id: str
    version: int
    revision: int
    token: str
    now: datetime

    def _at(self, due_at: datetime):
        return update(MetricWatch).where(
            MetricWatch.id == self.watch_id, MetricWatch.revision == self.revision,
            MetricWatch.active_version == self.version, MetricWatch.next_check_at == due_at,
            MetricWatch.state.in_(("shadow", "active")),
        ).values(updated_at=MetricWatch.updated_at).execution_options(synchronize_session=False)

    def _owned(self):
        return update(Progress).where(Progress.watch_id == self.watch_id, Progress.token == self.token)

    async def acquire(self, due_at: datetime) -> bool:
        async with SessionLocal() as session:
            # Serialize contenders on the existing watch row, including the
            # first claim after upgrading a database without progress rows.
            if (await session.execute(self._at(due_at))).rowcount != 1:
                return False
            row = await session.get(Progress, self.watch_id)
            if not row:
                row = Progress(watch_id=self.watch_id)
                session.add(row)
            if row.version != self.version:
                row.attempts = 0
            elif row.attempts >= MAX_FAILURES or (row.lease_until and row.lease_until > self.now):
                return False
            row.version = self.version
            row.token = self.token
            row.as_of = self.now
            row.lease_until = self.now + timedelta(seconds=90)
            row.error = ""
            await session.commit()
            return True

    async def fail(self) -> None:
        async with SessionLocal() as session:
            await session.execute(self._owned().values(
                token="", attempts=Progress.attempts + 1,
                lease_until=self.now + timedelta(minutes=1), error="检查中断，未推进排期",
            ))
            await session.commit()

    async def advance(
        self, due_at: datetime, upcoming: datetime, records: list[dict[str, Any]], *, finished: bool,
    ) -> bool:
        # Observation publication may commit one object at a time. Move the
        # cursor only after the full result returns. A takeover reuses those
        # observations via the existing publication and incident dedupe path.
        async with SessionLocal() as session:
            if (await session.execute(self._at(due_at).values(next_check_at=upcoming))).rowcount != 1:
                return False
            release = {"token": "", "lease_until": None} if finished else {}
            if (await session.execute(self._owned().values(attempts=0, **release))).rowcount != 1:
                return False
            stmt = insert_ignore(session, Period.__table__).on_conflict_do_nothing()
            await session.execute(stmt, [
                dict(watch_id=self.watch_id, version=self.version, due_at=due_at, **record) for record in records
            ])
            await session.commit()
            return True


async def check_claim(session: AsyncSession, watch_id: str) -> None:
    """Called while holding the watch publication lock, also for recursive subject checks."""
    claim = session.info.get("metric_schedule_claim")
    if claim and (claim.watch_id != watch_id or claim.token != await session.scalar(
        select(Progress.token).where(Progress.watch_id == watch_id)
    )):
        await session.rollback()
        raise ValueError("监控排期已被其他调度进程接管")


def coverage_records(
    ver: MetricWatchVersion, result: dict[str, Any], period: str, skipped: list[str], kind: str,
) -> list[dict[str, Any]]:
    records = [
        dict(period_end=day, scope_hash="", scope_label="", checked_at=None, kind="skipped", reason="业务日历休息日")
        for day in skipped
    ]
    subjects = list(result.get("subject_results", []))
    if result.get("overall_result"):
        subjects.append(result["overall_result"])
    if "subject_results" not in result:
        # A disconnected source publishes one temporary parent observation.
        # Per-object recovery retires that placeholder, so reconcile against
        # the frozen object roster even before the source becomes readable.
        target = extract_monitoring_target(rule_config=ver.rule_config)
        if result.get("status") in ("source_unavailable", "permission_revoked") and target["object_snapshot"]:
            for item in target["object_snapshot"]:
                scope = {**ver.scope, **item}
                records.append(dict(
                    period_end=period, scope_hash=canonical_scope_hash(scope), scope_label=format_scope_label(scope),
                    checked_at=None, kind=kind, reason="",
                ))
            if target["mode"] == "per_object":
                return records
        subjects.append(result)
    for subject in subjects:
        obs = subject.get("observation")
        if not obs or obs["period_end"] != period:
            raise ValueError("当前排期缺少检查结果")
        records.append(dict(
            period_end=period, scope_hash=obs["scope_hash"],
            scope_label=subject.get("scope_label") or " / ".join(str(x) for x in obs["scope"].values()) or "整体",
            checked_at=datetime.fromisoformat(obs["observed_at"]), kind=kind, reason="",
        ))
    if not subjects or result.get("subjects_truncated"):
        records.append(dict(
            period_end=period, scope_hash="", scope_label="", checked_at=None, kind="incomplete",
            reason="对象超过监控上限，请调整范围" if result.get("subjects_truncated") else "没有可检查的业务对象",
        ))
    return records


async def run_claim(claim: ScheduleClaim, due_at: datetime, execute_check) -> None:
    async with SessionLocal() as session:
        ver = (await session.scalars(select(MetricWatchVersion).where(
            MetricWatchVersion.watch_id == claim.watch_id, MetricWatchVersion.version == claim.version,
        ))).one()
    today, _ = settled_period(ver, claim.now)
    for index in range(MAX_PERIODS):
        period, skipped = settled_period(ver, due_at)
        upcoming = next_slot(ver, due_at, claim.now)
        kind = "gap_backfill" if period < today else "scheduled"
        async with SessionLocal() as session:
            session.info["metric_schedule_claim"] = claim
            result = await execute_check(
                session, watch_id=claim.watch_id, _expected_version=claim.version, target_period=period,
                trigger_kind=kind, trigger_ref=f"cron:{due_at.isoformat()}", as_of_dt=claim.now,
                run_diagnosis_inline=False,
            )
        if result.get("status") == "paused_definition_drifted":
            return
        records = coverage_records(ver, result, period, skipped, kind)
        finished = upcoming > claim.now or index + 1 == MAX_PERIODS
        if not await claim.advance(due_at, upcoming, records, finished=finished) or finished:
            return
        due_at = upcoming


async def schedule_health(session: AsyncSession, watch: MetricWatch, ver: MetricWatchVersion | None) -> dict[str, Any]:
    return (await schedule_health_many(session, [watch], {watch.id: ver} if ver else {}))[watch.id]


async def schedule_health_many(
    session: AsyncSession, watches: list[MetricWatch], versions: dict[str, MetricWatchVersion],
) -> dict[str, dict[str, Any]]:
    """Reconcile the selected versions, retaining a separate detail limit per watch."""
    selected = [(w.id, versions[w.id].version) for w in watches if w.id in versions]
    if not selected:
        return {w.id: _coverage(w, None, None, None, []) for w in watches}
    progress = {p.watch_id: p for p in await session.scalars(select(Progress).where(
        tuple_(Progress.watch_id, Progress.version).in_(selected)))}
    records = (
        select(Period, Observation.gate_status).select_from(Period)
        .outerjoin(Observation, and_(
            Observation.watch_id == Period.watch_id, Observation.version == Period.version,
            Observation.scope_hash == Period.scope_hash, Observation.period_end == Period.period_end,
            Observation.is_replay.is_(False), Observation.is_superseded.is_(False),
        ))
        .where(tuple_(Period.watch_id, Period.version).in_(selected))
    )
    # Calendar exclusions are per day. Checked rows are per (day, subject).
    missing = and_(Period.kind != "skipped", Observation.id.is_(None))
    stats = {row[0]: row[1:] for row in await session.execute(records.with_only_columns(
        Period.watch_id, func.count(), func.count(case((Period.kind == "skipped", 1))),
        func.count(case((missing, 1))),
        func.count(func.distinct(case((Period.kind == "gap_backfill", Period.period_end)))),
        func.max(case((Period.kind != "skipped", Period.period_end))),
    ).group_by(Period.watch_id))}
    # Keep missing records first and calculate the original check time only
    # for records that will actually be displayed.
    ranked = records.add_columns(func.row_number().over(
        partition_by=Period.watch_id,
        order_by=(case((missing, 0), else_=1), Period.period_end.desc(), Period.scope_hash),
    ).label("position")).subquery()
    slot = aliased(Period, ranked)
    prior = aliased(Observation)
    first_observed = select(func.min(prior.observed_at)).where(
        prior.watch_id == slot.watch_id, prior.version == slot.version,
        prior.period_end == slot.period_end, prior.scope_hash == slot.scope_hash,
        prior.is_replay.is_(False),
    ).correlate(slot).scalar_subquery()
    details = select(slot, ranked.c.gate_status, func.coalesce(slot.checked_at, first_observed)).where(
        ranked.c.position <= DETAIL_LIMIT).order_by(slot.watch_id, ranked.c.position)
    grouped: dict[str, list] = {}
    for row in await session.execute(details):
        grouped.setdefault(row[0].watch_id, []).append(row)
    return {
        w.id: _coverage(w, versions.get(w.id), progress.get(w.id), stats.get(w.id), grouped.get(w.id, []))
        for w in watches
    }


def _coverage(watch: MetricWatch, ver: MetricWatchVersion | None, progress: Progress | None,
              stats: tuple | None, rows: list) -> dict[str, Any]:
    version = ver.version if ver else None
    due = watch.next_check_at
    # A scheduler driven by an external clock supplies its own as-of instant.
    now = utcnow() if settings.scheduler or not progress else progress.as_of
    pending = bool(due and due <= now and watch.state in ("active", "shadow"))
    pending_from = None
    if pending and due and ver:
        try:
            pending_from, _ = settled_period(ver, due)
        except ValueError:
            pass  # The error state below still exposes the invalid calendar and due time.
    total, skipped, gaps, backfilled, last_period = stats or (0, 0, 0, 0, None)
    error = progress.error if progress and pending else ""
    retry_available = bool(error and progress and progress.attempts >= MAX_FAILURES)
    if watch.state not in ("active", "shadow"):
        state = "paused" if watch.state == "paused" else "disabled"
    elif not due:
        state = "disabled"
    elif error:
        state = "failed"
        error += "，已停止自动重试。请核查来源后从原业务期重新补查" if retry_available else "，稍后自动重试"
    elif pending:
        state = "checking" if progress and progress.token and progress.lease_until > now else "pending"
    elif gaps:
        state = "incomplete"
    elif not progress:
        state = "waiting"
    else:
        state = "complete"
    return {
        "state": state, "version": version, "last_period": last_period, "pending_from": pending_from,
        "pending_due_at": due.isoformat() if pending and due else None, "error": error, "retry_available": retry_available,
        "backfilled_periods": backfilled, "skipped_periods": skipped,
        "total_records": total, "missing_records": gaps,
        "items": [
            {
                "period": rec.period_end, "scope_hash": rec.scope_hash, "scope_label": rec.scope_label,
                "due_at": rec.due_at.isoformat(), "checked_at": checked_at.isoformat() if checked_at else None,
                "kind": rec.kind, "gate_status": gate,
                "reason": rec.reason or ("缺少有效观察" if not gate else ""),
            } for rec, gate, checked_at in rows
        ],
    }
