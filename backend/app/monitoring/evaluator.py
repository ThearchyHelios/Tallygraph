"""Unified Watch Period Evaluator, Zero-Safe Config Helpers & Streak Continuity Engine.

Single source of truth shared by BOTH historical replay (`replay.py`) and live watch execution (`worker.py`):
- Guarantees 100% identical observation evaluation, base-period selection, reconciliation gate,
  quality status, trust level, and streak updates between historical replay and online daily execution.
- Enforces calendar/grain-aware consecutive breach & recovery continuity across date gaps,
  month/year boundaries, explicit non-production calendar skips, version rule changes, missing/incomplete
  periods, pause/resume gaps, and historical revisions.
- Zero-safe integer/float extraction (`opt_int` / `opt_float`) distinguishing `None` / omitted keys
  from legitimate `0` values (e.g., `max_depth=0`, `max_hops=0`, `max_llm_calls=0`).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatchVersion
from app.monitoring.policy import RuleEvalResult, SeriesPoint, evaluate_observation_point
from app.monitoring.quality import ReconciliationReport, _canonical_sha256
from app.monitoring.reconcile import reconcile_metric_periods

_ISO_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$", re.IGNORECASE)
_ISO_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})(?:-01)?$")

INVALID_STREAK_GATES = frozenset({
    "missing_data",
    "delayed_data",
    "data_quality_blocked",
    "insufficient_history",
    "permission_revoked",
    "source_unavailable",
})


def opt_int(mapping: Mapping[str, Any] | None, key: str, default: int) -> int:
    """Extract an integer preserving legitimate `0`; falls back to `default` ONLY when missing or `None`."""
    if not mapping or key not in mapping or mapping[key] is None:
        return default
    raw = mapping[key]
    if isinstance(raw, str) and not raw.strip():
        return default
    return int(raw)


def opt_float(mapping: Mapping[str, Any] | None, key: str, default: float) -> float:
    """Extract a float preserving legitimate `0.0`; falls back to `default` ONLY when missing or `None`."""
    if not mapping or key not in mapping or mapping[key] is None:
        return default
    raw = mapping[key]
    if isinstance(raw, str) and not raw.strip():
        return default
    return float(raw)


_WEEKDAY_TO_INT: dict[str, int] = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


def extract_skip_calendar_config(
    rule_config: Mapping[str, Any] | None,
    baseline_config: Mapping[str, Any] | None = None,
) -> tuple[set[str], bool]:
    """Read explicit non-production skip tags & weekend-skip flag from watch configs."""
    r = dict(rule_config or {})
    b = dict(baseline_config or {})
    raw_tags = r.get("skip_calendar_tags")
    if raw_tags is None:
        raw_tags = b.get("skip_calendar_tags")
    tags = {str(t).strip().lower() for t in (raw_tags or []) if str(t).strip()}
    skip_weekends = bool(r.get("skip_weekends", b.get("skip_weekends", False)))
    raw_nwd = r.get("non_working_days") if r.get("non_working_days") is not None else b.get("non_working_days")
    nwd_norm = {str(d).strip().lower() for d in (raw_nwd or []) if str(d).strip()}
    if not skip_weekends and {"sat", "sun"}.issubset(nwd_norm):
        skip_weekends = True
    return tags, skip_weekends


def extract_full_calendar_policy(
    rule_config: Mapping[str, Any] | None,
    baseline_config: Mapping[str, Any] | None = None,
    *,
    calendar_ref: str = "",
    calendar_tags: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Extract unified skip-calendar policy (tags, weekends, arbitrary non_working_days, explicit non_working_dates)."""
    tags, skip_weekends = extract_skip_calendar_config(rule_config, baseline_config)
    r = dict(rule_config or {})
    b = dict(baseline_config or {})
    cal_ref = str(calendar_ref or r.get("calendar_ref") or b.get("calendar_ref") or "").strip().lower()
    raw_nwd = r.get("non_working_days") if r.get("non_working_days") is not None else b.get("non_working_days")
    nwd = [str(d).strip() for d in (raw_nwd or []) if str(d).strip().lower() in _WEEKDAY_TO_INT]
    if cal_ref == "workdays_mon_fri":
        skip_weekends = True
        if not nwd:
            nwd = ["Sat", "Sun"]
    raw_dates = r.get("non_working_dates") if r.get("non_working_dates") is not None else b.get("non_working_dates")
    nw_dates = [str(d).strip()[:10] for d in (raw_dates or []) if _parse_iso_date(str(d).strip()[:10]) is not None]
    if calendar_tags:
        for dt_k, tag_v in calendar_tags.items():
            if str(tag_v or "").strip().lower() in (tags or {"non_working_day", "holiday", "planned_shutdown"}):
                if str(dt_k).strip()[:10] not in nw_dates:
                    nw_dates.append(str(dt_k).strip()[:10])
    return {
        "skip_calendar_tags": tags,
        "skip_weekends": skip_weekends,
        "non_working_days": nwd,
        "non_working_dates": sorted(set(nw_dates)),
        "calendar_ref": cal_ref,
    }


def version_continuity_signature(ver: MetricWatchVersion) -> str:
    """Canonical fingerprint of a watch version's rule/baseline/scope semantics for streak inheritance."""
    r_cfg = dict(ver.rule_config or {})
    rule_core = {
        k: r_cfg.get(k)
        for k in (
            "direction",
            "change_unit",
            "op",
            "threshold",
            "value",
            "lower",
            "upper",
            "drop_pp",
            "rise_pp",
            "drop_pct",
            "rise_pct",
            "threshold_delta",
            "z_threshold",
            "require_both_delta_and_z",
            "consecutive",
            "recover_pp",
            "recover_pct",
            "recover_abs",
            "recover_value",
            "recover_periods",
            "skip_calendar_tags",
            "skip_weekends",
            "non_working_days",
            "non_working_dates",
            "business_day_cutoff_hour",
            "monitoring_target",
        )
        if k in r_cfg
    }
    return _canonical_sha256({
        "metric_key": ver.metric_key,
        "definition_hash": ver.definition_hash,
        "grain": ver.grain or "day",
        "scope_hash": ver.scope_hash,
        "calendar_ref": ver.calendar_ref or "",
        "baseline": dict(ver.baseline_config or {}),
        "rule_core": rule_core,
        "require_verified_trust": bool(ver.require_verified_trust),
    })


def _parse_iso_date(period: str) -> date | None:
    try:
        return date.fromisoformat(str(period).strip()[:10])
    except ValueError:
        return None


def iter_intermediate_periods(prev_period: str, target_period: str, grain: str = "day") -> list[str]:
    """Return every expected period strictly between `prev_period` and `target_period` for the given grain.

    Handles cross-month, cross-year, leap-year, ISO week (52/53-week years), and month boundaries cleanly.
    Returns an empty list when `target_period` is the immediate next period after `prev_period`.
    """
    p_str = str(prev_period or "").strip()
    t_str = str(target_period or "").strip()
    if not p_str or not t_str or t_str <= p_str:
        return []

    g = str(grain or "day").strip().lower()
    out: list[str] = []

    if g == "day":
        pd = _parse_iso_date(p_str)
        td = _parse_iso_date(t_str)
        if pd is None or td is None or td <= pd:
            return []
        cur = pd + timedelta(days=1)
        # Cap at 400 days to guard pathological inputs while preserving exact gap detection
        limit = 400
        while cur < td and len(out) < limit:
            out.append(cur.isoformat())
            cur += timedelta(days=1)
        return out

    if g == "week":
        mp = _ISO_WEEK_RE.match(p_str)
        mt = _ISO_WEEK_RE.match(t_str)
        if mp and mt:
            pd = date.fromisocalendar(int(mp.group(1)), int(mp.group(2)), 1)
            td = date.fromisocalendar(int(mt.group(1)), int(mt.group(2)), 1)
            cur = pd + timedelta(days=7)
            while cur < td and len(out) < 120:
                iso = cur.isocalendar()
                out.append(f"{iso.year:04d}-W{iso.week:02d}")
                cur += timedelta(days=7)
            return out
        pd = _parse_iso_date(p_str)
        td = _parse_iso_date(t_str)
        if pd is None or td is None or td <= pd:
            return []
        cur = pd + timedelta(days=7)
        while cur < td and len(out) < 120:
            out.append(cur.isoformat())
            cur += timedelta(days=7)
        return out

    if g == "month":
        mp = _ISO_MONTH_RE.match(p_str)
        mt = _ISO_MONTH_RE.match(t_str)
        if not mp or not mt:
            return []
        use_day_suffix = len(t_str) >= 10 and t_str.endswith("-01")
        py, pm = int(mp.group(1)), int(mp.group(2))
        ty, tm = int(mt.group(1)), int(mt.group(2))
        cur_m = py * 12 + (pm - 1) + 1
        end_m = ty * 12 + (tm - 1)
        while cur_m < end_m and len(out) < 120:
            y, m0 = divmod(cur_m, 12)
            out.append(f"{y:04d}-{m0 + 1:02d}-01" if use_day_suffix else f"{y:04d}-{m0 + 1:02d}")
            cur_m += 1
        return out

    return []


def is_explicitly_skipped_period(
    period: str,
    *,
    grain: str = "day",
    calendar_tags: Mapping[str, str] | None = None,
    skip_calendar_tags: set[str] | frozenset[str] = frozenset(),
    skip_weekends: bool = False,
    non_working_days: Sequence[str] | None = None,
    non_working_dates: Sequence[str] | None = None,
    calendar_ref: str = "",
) -> bool:
    """Return True ONLY when `period` is explicitly marked as a non-production/skipped calendar period."""
    p_iso = str(period or "").strip()[:10]
    tag = str((calendar_tags or {}).get(period) or (calendar_tags or {}).get(p_iso) or "").strip().lower()
    if tag and tag in skip_calendar_tags:
        return True
    if non_working_dates and p_iso in {str(x).strip()[:10] for x in non_working_dates}:
        return True
    if str(grain or "day").strip().lower() == "day":
        d = _parse_iso_date(p_iso)
        if d is not None:
            if (skip_weekends or str(calendar_ref or "").strip().lower() == "workdays_mon_fri") and d.weekday() >= 5:
                return True
            if non_working_days:
                wd_set = {_WEEKDAY_TO_INT[str(x).strip().lower()] for x in non_working_days if str(x).strip().lower() in _WEEKDAY_TO_INT}
                if d.weekday() in wd_set:
                    return True
    return False


@dataclass(frozen=True)
class StreakContinuity:
    inherited: bool
    prev_breach: int
    prev_recover: int
    reset_reason: str | None = None
    missed_periods: list[str] = field(default_factory=list)
    skipped_periods: list[str] = field(default_factory=list)


def resolve_streak_continuity(
    *,
    prev_period: str | None,
    target_period: str,
    grain: str,
    prev_gate_status: str | None,
    prev_breach: int,
    prev_recover: int,
    has_active_incident: bool,
    calendar_tags: Mapping[str, str] | None = None,
    skip_calendar_tags: set[str] | frozenset[str] = frozenset(),
    skip_weekends: bool = False,
    non_working_days: Sequence[str] | None = None,
    non_working_dates: Sequence[str] | None = None,
    calendar_ref: str = "",
    same_rule_signature: bool = True,
) -> StreakContinuity:
    """Decide deterministically whether `target_period` may inherit breach/recovery streaks from `prev_period`."""
    if not prev_period:
        return StreakContinuity(inherited=False, prev_breach=0, prev_recover=0, reset_reason="no_prior_observation")

    if not same_rule_signature:
        return StreakContinuity(
            inherited=False,
            prev_breach=0,
            prev_recover=0,
            reset_reason="version_rule_changed",
        )

    intermediates = iter_intermediate_periods(prev_period, target_period, grain)
    skipped: list[str] = []
    missed: list[str] = []
    for p in intermediates:
        if is_explicitly_skipped_period(
            p,
            grain=grain,
            calendar_tags=calendar_tags,
            skip_calendar_tags=skip_calendar_tags,
            skip_weekends=skip_weekends,
            non_working_days=non_working_days,
            non_working_dates=non_working_dates,
            calendar_ref=calendar_ref,
        ):
            skipped.append(p)
        else:
            missed.append(p)

    if missed:
        return StreakContinuity(
            inherited=False,
            prev_breach=0,
            prev_recover=0,
            reset_reason="period_gap",
            missed_periods=missed,
            skipped_periods=skipped,
        )

    # Check if immediately preceding period itself was invalid/missing/quality-blocked
    if prev_gate_status in INVALID_STREAK_GATES:
        # Data gaps NEVER advance recovery; an active incident retains its breach state (never faked normal),
        # while an unconfirmed pre-breach warning MUST NOT bridge across a missing/incomplete period!
        eff_breach = prev_breach if has_active_incident else 0
        return StreakContinuity(
            inherited=bool(has_active_incident and eff_breach > 0),
            prev_breach=eff_breach,
            prev_recover=0,
            reset_reason=None if has_active_incident else f"prev_{prev_gate_status}",
            skipped_periods=skipped,
        )

    return StreakContinuity(
        inherited=True,
        prev_breach=max(0, int(prev_breach or 0)),
        prev_recover=max(0, int(prev_recover or 0)),
        reset_reason=None,
        skipped_periods=skipped,
    )


@dataclass
class WatchPeriodEvaluation:
    """Unified output of evaluating one watch period (shared identically by replay & live worker)."""

    eval_res: RuleEvalResult
    reconciliation: ReconciliationReport | None
    quality_status: str
    trust_level: str
    quality_blocked: bool
    quality_block_reason: str
    continuity: StreakContinuity


async def evaluate_watch_period(
    session: AsyncSession,
    *,
    ver: MetricWatchVersion,
    metric: SemanticMetric,
    source: DataSource,
    eff_scope: Mapping[str, Any],
    target_period: str,
    series: Sequence[SeriesPoint],
    entities: Sequence[Any],
    prev_period: str | None,
    prev_gate_status: str | None,
    prev_breach: int,
    prev_recover: int,
    has_active_incident: bool,
    same_rule_signature: bool = True,
    run_reconciliation: bool = True,
    as_of_dt: datetime | None = None,
    as_of_local_date: date | None = None,
    paired_reports: dict[tuple[str, str], ReconciliationReport] | None = None,
) -> WatchPeriodEvaluation:
    """Evaluate a single watch period using the exact shared quality gate + rule engine."""
    b_cfg = dict(ver.baseline_config or {})
    r_cfg = dict(ver.rule_config or {})
    grain = ver.grain or "day"
    tz_name = ver.timezone or "Asia/Shanghai"
    cal_tags = dict(ver.calendar_tags or {})
    cal_policy = extract_full_calendar_policy(r_cfg, b_cfg, calendar_ref=ver.calendar_ref)

    continuity = resolve_streak_continuity(
        prev_period=prev_period,
        target_period=target_period,
        grain=grain,
        prev_gate_status=prev_gate_status,
        prev_breach=prev_breach,
        prev_recover=prev_recover,
        has_active_incident=has_active_incident,
        calendar_tags=cal_tags,
        skip_calendar_tags=cal_policy["skip_calendar_tags"],
        skip_weekends=cal_policy["skip_weekends"],
        non_working_days=cal_policy["non_working_days"],
        non_working_dates=cal_policy["non_working_dates"],
        calendar_ref=cal_policy["calendar_ref"],
        same_rule_signature=same_rule_signature,
    )

    by_p = {p.period: p for p in series}
    target_pt = by_p.get(target_period)
    target_val = target_pt.value if target_pt is not None else None
    strict_prior = [p for p in series if p.period < target_period]
    latest_data_period = max((p.period for p in series if p.period <= target_period), default=None)

    # 1. Preliminary rule evaluation -> deterministically picks `actual_base_period` matching watch baseline rule
    pre_eval = evaluate_observation_point(
        target_period=target_period,
        target_value=target_val,
        history=strict_prior,
        baseline_config=b_cfg,
        rule_config=r_cfg,
        unit=str(metric.unit or ""),
        grain=grain,
        timezone_name=tz_name,
        target_calendar_tag=str(cal_tags.get(target_period) or ""),
        prev_consecutive_breach=continuity.prev_breach,
        prev_consecutive_recover=continuity.prev_recover,
        has_active_incident=has_active_incident,
        as_of_dt=as_of_dt,
        latest_data_period=latest_data_period,
    )

    # 2. Data Quality & Independent Reconciliation Gate (always aligned to `pre_eval.actual_base_period`!)
    rec_report: ReconciliationReport | None = None
    quality_blocked = False
    quality_block_reason = ""
    if target_val is None:
        quality_status = pre_eval.gate_status  # "missing_data" or "delayed_data"
        trust_level = "blocked_insufficient_data"
    else:
        quality_status = "unverified_fast_preview" if not run_reconciliation else "passed"
        trust_level = "unverified_observational"

    rec_base_period = pre_eval.actual_base_period or (strict_prior[-1].period if strict_prior else None)

    if run_reconciliation and target_val is not None and rec_base_period is not None:
        eff_as_of_date = as_of_local_date
        if eff_as_of_date is None:
            if as_of_dt is not None:
                tz = ZoneInfo(tz_name)
                eff_as_of_date = (
                    as_of_dt.astimezone(tz) if as_of_dt.tzinfo else as_of_dt.replace(tzinfo=timezone.utc).astimezone(tz)
                ).date()
            else:
                td = _parse_iso_date(target_period)
                eff_as_of_date = (td + timedelta(days=1)) if td is not None else date.today()

        # Paired simulations share this mapping only within one authorized subject,
        # calendar, definition and reconciliation specification.
        pair = (rec_base_period, target_period)
        if paired_reports is not None and pair in paired_reports:
            rec_report = paired_reports[pair]
        else:
            rec_report = await reconcile_metric_periods(
                session,
                metric=metric,
                source=source,
                base_period=rec_base_period,
                target_period=target_period,
                scope=eff_scope,
                time_grain=grain,
                timezone_name=tz_name,
                as_of_date=eff_as_of_date,
                reconcile_spec=ver.reconcile_spec,
                calendar_tags=cal_tags or None,
                base_definition_hash=ver.definition_hash,
                entities=entities,
            )
            if paired_reports is not None:
                paired_reports[pair] = rec_report
        quality_status = rec_report.quality_status
        trust_level = rec_report.trust_level
        if rec_report.blocks_attribution:
            quality_blocked = True
            quality_block_reason = "; ".join(b.message for b in rec_report.blockers[:2])
        elif ver.require_verified_trust and rec_report.trust_level != "verified_trusted":
            quality_blocked = True
            quality_block_reason = "监控策略要求独立验证可信口径（require_verified_trust=true），当前未通过独立复算。"

    # 3. Final evaluation applying quality verdict while preserving attempted baseline metadata
    eval_res = (
        evaluate_observation_point(
            target_period=target_period,
            target_value=target_val,
            history=strict_prior,
            baseline_config=b_cfg,
            rule_config=r_cfg,
            unit=str(metric.unit or ""),
            grain=grain,
            timezone_name=tz_name,
            target_calendar_tag=str(cal_tags.get(target_period) or ""),
            prev_consecutive_breach=continuity.prev_breach,
            prev_consecutive_recover=continuity.prev_recover,
            has_active_incident=has_active_incident,
            quality_blocked=True,
            quality_block_reason=quality_block_reason,
            as_of_dt=as_of_dt,
            latest_data_period=latest_data_period,
            pre_expected_value=pre_eval.expected_value,
            pre_actual_base_period=pre_eval.actual_base_period,
            pre_actual_base_value=pre_eval.actual_base_value,
        )
        if quality_blocked
        else pre_eval
    )

    # Record auditable continuity & quality metadata identically on replay & live runs
    if continuity.reset_reason:
        eval_res.details["streak_reset_reason"] = continuity.reset_reason
    if continuity.missed_periods:
        eval_res.details["missed_periods"] = list(continuity.missed_periods[:20])
    if continuity.skipped_periods:
        eval_res.details["skipped_periods"] = list(continuity.skipped_periods[:20])
    eval_res.details["quality_status"] = quality_status
    eval_res.details["trust_level"] = trust_level

    return WatchPeriodEvaluation(
        eval_res=eval_res,
        reconciliation=rec_report,
        quality_status=quality_status,
        trust_level=trust_level,
        quality_blocked=quality_blocked,
        quality_block_reason=quality_block_reason,
        continuity=continuity,
    )
