"""Scheduled, Event-Driven & Manual Metric Watch Execution Pipeline (`worker.py`).

Reuses AgentLab's existing scheduler (`app.scheduler.loop` & `app.scheduler.cron`),
trigger events (`TriggerEvent`), authorization (`app.api.deps` / `User`), metric reconciliation,
policy engine, diagnosis + bounded autonomous investigator, incident lifecycle,
and silent-default notification boundary.

Key guarantees:
- Normal periods stop immediately after recording the observation (ZERO LLM calls, ZERO L1-L3 queries).
- Atomic observation claiming with lease expiration (`claim_pending_observations`) supports
  multi-process workers, retries with backoff, timeout control, and crash recovery.
- Late-arriving or revised data with a changed `input_digest` creates a superseding observation
  (`supersedes_id`) and marks the prior observation `is_superseded=True`; identical retransmission
  deduplicates cleanly with zero duplicate jobs or notifications.
- Re-checks `definition_hash` drift and `execution_principal_ref` authorization on every run.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.entities import list_entities
from app.data.semantic_metrics import MetricNotFound, get_metric
from app.db.base import SessionLocal, current_owner, new_id, utcnow
from app.db.models import DataSource
from app.db.models_monitoring import (
    MetricIncident,
    MetricObservation,
    MetricWatch,
    MetricWatchVersion,
)
from app.db.models_triggers import TriggerEvent
from app.monitoring.diagnose import (
    DiagnosisRequest,
    authorize_diagnosis_access,
    execute_metric_diagnosis,
    resolve_diagnosis_scope,
)
from app.monitoring.episodes import (
    attach_diagnosis_to_incident,
    incident_for_observation,
    record_breach_on_incident,
    record_recovery_on_incident,
    record_superseded_on_incident,
)
from app.monitoring.evaluator import (
    evaluate_watch_period,
    extract_full_calendar_policy,
    is_explicitly_skipped_period,
    iter_intermediate_periods,
    opt_float,
    opt_int,
    version_continuity_signature,
)
from app.monitoring.notifications import evaluate_and_dispatch_notification
from app.monitoring.observation_history import lock_watch, publish_observation
from app.monitoring.policy import SeriesPoint
from app.monitoring.quality import _canonical_sha256, snapshot_metric_definition
from app.monitoring.replay import fetch_metric_series
from app.monitoring.store import _compute_next_check_at, serialize_observation
from app.monitoring.subjects import (
    SubjectSpec,
    extract_monitoring_target,
    fetch_grouped_metric_series,
    resolve_monitoring_subjects,
)

logger = logging.getLogger(__name__)


async def _resolve_watch_principal(session: AsyncSession, ver: MetricWatchVersion, explicit_principal: Any = None) -> Any:
    """Resolve the explicit execution principal for automated watch runs (NEVER escalates to default admin)."""
    if explicit_principal is not None:
        return explicit_principal
    from app.api import deps

    mode = deps.auth_mode()
    ref = str(ver.execution_principal_ref or "").strip()
    if mode == "off":
        return ref or "monitoring_worker"

    if not ref:
        raise PermissionError("监控版本缺少显式执行主体 execution_principal_ref，禁止后台提权执行")

    from app.auth.sessions import groups_of
    from app.db.models_identity import User

    urow = (await session.execute(select(User).where(User.username == ref))).scalar_one_or_none()
    if urow is None or getattr(urow, "disabled", False):
        raise PermissionError(f"监控执行主体「{ref}」不存在或已停用")
    grps = await groups_of(session, urow.id)
    eff_role = "user" if getattr(urow, "kind", None) == "service" else str(urow.role or "user")
    return deps.Principal(
        username=urow.username,
        role=eff_role,  # type: ignore[arg-type]
        display_name=urow.display_name or urow.username,
        user_id=urow.id,
        groups=grps,
        verified=True,
        mode=mode,
    )


def _compute_input_digest(
    *,
    watch_id: str,
    version: int,
    scope_hash: str,
    period_end: str,
    definition_hash: str,
    metric_value: float | None,
    base_period: str | None,
    base_value: float | None,
    quality_status: str,
    trust_level: str,
    row_count: int | None = None,
    numerator: str | None = None,
    denominator: str | None = None,
    deduction: str | None = None,
    observed_sub_grains: list[str] | None = None,
    gate_status: str | None = None,
    consecutive_breach_count: int | None = None,
    consecutive_recover_count: int | None = None,
) -> str:
    return _canonical_sha256({
        "watch_id": watch_id,
        "version": version,
        "scope_hash": scope_hash,
        "period_end": period_end,
        "definition_hash": definition_hash,
        "metric_value": round(metric_value, 6) if metric_value is not None else None,
        "base_period": base_period,
        "base_value": round(base_value, 6) if base_value is not None else None,
        "quality_status": quality_status,
        "trust_level": trust_level,
        "row_count": row_count,
        "numerator": numerator,
        "denominator": denominator,
        "deduction": deduction,
        "observed_sub_grains": sorted(observed_sub_grains) if observed_sub_grains else None,
        "gate_status": gate_status,
        "consecutive_breach_count": consecutive_breach_count,
        "consecutive_recover_count": consecutive_recover_count,
    })


def _default_settled_period(grain: str, tz_name: str, now: datetime) -> str:
    tz = ZoneInfo(tz_name or "Asia/Shanghai")
    local_now = now.astimezone(tz) if now.tzinfo else now.replace(tzinfo=timezone.utc).astimezone(tz)
    yesterday = (local_now - timedelta(days=1)).date()
    if grain == "month":
        first_this = local_now.date().replace(day=1)
        last_prev = first_this - timedelta(days=1)
        return f"{last_prev.year:04d}-{last_prev.month:02d}"
    return yesterday.isoformat()


async def _record_blocked_gate_observation(
    session: AsyncSession,
    *,
    watch: MetricWatch,
    ver: MetricWatchVersion,
    eff_period: str,
    now: datetime,
    gate_status: str,
    error_msg: str,
    unit: str,
    trigger_kind: str,
    trigger_ref: str | None,
    scope_payload: Mapping[str, Any] | None = None,
    scope_hash: str | None = None,
) -> dict[str, Any]:
    """Persist an auditable blocked observation (permission_revoked / source_unavailable) without fabricating a drop."""
    eff_scope = dict(scope_payload) if scope_payload is not None else dict(ver.scope or {})
    eff_shash = scope_hash or ver.scope_hash
    clean_err = str(error_msg or gate_status)[:600]
    digest = _compute_input_digest(
        watch_id=watch.id,
        version=ver.version,
        scope_hash=eff_shash,
        period_end=eff_period,
        definition_hash=ver.definition_hash,
        metric_value=None,
        base_period=None,
        base_value=None,
        quality_status="blocked",
        trust_level="blocked_insufficient_data",
        gate_status=gate_status,
    )
    await lock_watch(session, watch)
    revision = await publish_observation(
        session, watch, now=now, error=clean_err,
        id=new_id(),
        version=ver.version,
        scope_hash=eff_shash,
        scope_payload=eff_scope,
        period_start=eff_period,
        period_end=eff_period,
        input_digest=digest,
        data_version_ref=f"def:{ver.definition_hash[:12]}",
        trigger_kind=trigger_kind,
        trigger_ref=trigger_ref,
        unit=unit,
        quality_status="blocked",
        trust_level="blocked_insufficient_data",
        gate_status=gate_status,
        breached=False,
        consecutive_breach_count=0,
        consecutive_recover_count=0,
        diagnosis_status="skipped_quality",
        attempts=0,
        max_attempts=3,
        is_superseded=False,
        is_replay=False,
        rule_eval={
            "gate_status": gate_status,
            "triggered": False,
            "recovered": False,
            "reasons": [clean_err],
        },
        quality_summary={"error": clean_err, "gate_status": gate_status},
        last_error=clean_err,
        observed_at=now,
        created_at=now,
        updated_at=now,
    )
    await session.commit()
    return {
        "ok": False,
        "status": gate_status,
        "watch_id": watch.id,
        "version": ver.version,
        "period": eff_period,
        "observation": serialize_observation(revision.row),
        "deduplicated": revision.reused,
        "error": clean_err,
        "notifications_sent": 0,
    }


async def execute_watch_check(
    session: AsyncSession,
    *,
    watch_id: str,
    target_period: str | None = None,
    trigger_kind: str = "manual",
    trigger_ref: str | None = None,
    as_of_dt: datetime | None = None,
    principal: Any = None,
    run_diagnosis_inline: bool = True,
    backfill_missing_periods: bool = False,
    _cascade_depth: int = 0,
    _expected_version: int | None = None,
    _subject_override: SubjectSpec | None = None,
    _prefetched_series: list[SeriesPoint] | None = None,
    planner_fn: Callable[[dict[str, Any]], Awaitable[Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    narrative_fn: Callable[[dict[str, Any]], Awaitable[str] | str] | None = None,
    sender_fn: Callable[[dict[str, Any], dict[str, Any]], Awaitable[bool] | bool] | None = None,
) -> dict[str, Any]:
    """Run one complete check cycle for a watch: freeze -> quality gate -> rule -> dedupe -> incident -> diagnose."""
    now = as_of_dt or utcnow()
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        raise ValueError(f"找不到监控任务「{watch_id}」")

    ver_num = watch.active_version or watch.latest_version
    if _expected_version is not None and (ver_num != _expected_version or watch.state not in ("shadow", "active")):
        raise ValueError("任务已停用或生效版本已切换")
    if not ver_num:
        raise ValueError("监控任务尚未保存不可变配置版本，无法执行检查")

    ver = (
        await session.execute(
            select(MetricWatchVersion).where(
                MetricWatchVersion.watch_id == watch.id,
                MetricWatchVersion.version == ver_num,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise ValueError(f"监控任务「{watch.id}」缺少版本 v{ver_num}")

    eff_period = (target_period or _default_settled_period(ver.grain or "day", ver.timezone, now)).strip()

    try:
        metric = await get_metric(session, ver.metric_key)
    except MetricNotFound as exc:
        watch.last_error = str(exc)
        await session.commit()
        raise ValueError(str(exc)) from exc

    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        return await _record_blocked_gate_observation(
            session,
            watch=watch,
            ver=ver,
            eff_period=eff_period,
            now=now,
            gate_status="source_unavailable",
            error_msg=f"数据源不可用或已停用：{metric.source_id}（未判定为业务下降）",
            unit=str(metric.unit or ""),
            trigger_kind=trigger_kind,
            trigger_ref=trigger_ref,
        )

    # 1. Definition hash drift guard: pause watch if metric formula drifted from frozen version!
    all_entities = await list_entities(session)
    cur_snap = snapshot_metric_definition(metric, entities=all_entities, timezone_name=ver.timezone)
    if cur_snap.definition_hash != ver.definition_hash:
        watch.state = "paused"
        watch.next_check_at = None
        watch.last_error = (
            f"指标「{ver.metric_key}」定义指纹已变化（冻结 {ver.definition_hash[:12]} vs 当前 {cur_snap.definition_hash[:12]}），"
            "已自动暂停监控并要求重新核准版本。"
        )
        watch.revision = int(watch.revision or 1) + 1
        watch.updated_at = utcnow()
        await session.commit()
        return {
            "ok": False,
            "status": "paused_definition_drifted",
            "watch_id": watch.id,
            "period": eff_period,
            "error": watch.last_error,
            "notifications_sent": 0,
        }

    # 2. Explicit execution principal & authorization re-verification
    try:
        eff_principal = await _resolve_watch_principal(session, ver, explicit_principal=principal)
        actor_label, _, _ = await authorize_diagnosis_access(
            session,
            metric=metric,
            principal=eff_principal,
            require_explicit_when_auth_on=True,
        )
    except PermissionError as exc:
        return await _record_blocked_gate_observation(
            session,
            watch=watch,
            ver=ver,
            eff_period=eff_period,
            now=now,
            gate_status="permission_revoked",
            error_msg=str(exc),
            unit=str(metric.unit or ""),
            trigger_kind=trigger_kind,
            trigger_ref=trigger_ref,
        )

    eff_scope, scope_label = resolve_diagnosis_scope(
        metric,
        source_name=source.name,
        dialect=source.kind,
        raw_scope=ver.scope or {},
        strict=False,
    )

    # 3. Fetch bounded historical series strictly up to `eff_period` (zero future leakage!)
    b_cfg = dict(ver.baseline_config or {})
    r_cfg = dict(ver.rule_config or {})
    target_cfg = extract_monitoring_target(rule_config=r_cfg)
    lookback_days = max(
        opt_int(b_cfg, "lookback_weeks", 8) * 7 + 7,
        opt_int(b_cfg, "lookback_periods", 14) + 7,
        35,
    )
    if str(b_cfg.get("kind") or "") == "yoy_same_period":
        lookback_days = max(lookback_days, 380)
    t_date = date.fromisoformat(eff_period[:10])
    from_iso = (t_date - timedelta(days=lookback_days)).isoformat()

    # Multi-subject dispatch (`per_object` | `both`) via ONE batched grouped SQL query!
    if _subject_override is None and target_cfg["mode"] in ("per_object", "both"):
        try:
            subj_info = await resolve_monitoring_subjects(
                session,
                metric=metric,
                source=source,
                base_scope=eff_scope,
                target_cfg=target_cfg,
                entities=all_entities,
                date_from=from_iso,
                date_to=eff_period[:10],
                principal=eff_principal,
            )
            split_dims = subj_info["split_dims"]
            grouped_series = (
                await fetch_grouped_metric_series(
                    metric=metric,
                    source=source,
                    base_scope=eff_scope,
                    split_dims=split_dims,
                    grain=ver.grain or "day",
                    date_from=from_iso,
                    date_to=eff_period[:10],
                    entities=all_entities,
                    calendar_tags=ver.calendar_tags or {},
                )
                if split_dims
                else {}
            )
            overall_series: list[SeriesPoint] = []
            if target_cfg["mode"] == "both" or not split_dims:
                _, _, overall_series = await fetch_metric_series(
                    session,
                    metric_key=ver.metric_key,
                    scope=eff_scope,
                    grain=ver.grain or "day",
                    date_from=from_iso,
                    date_to=eff_period[:10],
                    entities=all_entities,
                    calendar_tags=ver.calendar_tags or {},
                )
        except Exception as exc:  # noqa: BLE001 - network / datasource disconnect NEVER fabricates a drop!
            logger.warning("数据源连接或查询失败（watch=%s period=%s）: %s", watch.id, eff_period, exc)
            return await _record_blocked_gate_observation(
                session,
                watch=watch,
                ver=ver,
                eff_period=eff_period,
                now=now,
                gate_status="source_unavailable",
                error_msg=f"数据源连接或查询中断（{type(exc).__name__}），已阻断判定，不视为业务下降",
                unit=str(metric.unit or ""),
                trigger_kind=trigger_kind,
                trigger_ref=trigger_ref,
            )

        # For an overall calculation the placeholder must remain until the
        # overall result is actually published (and linked to its predecessor).
        # Per-object only watches have no such aggregate slot on success.
        if not any(subject.is_overall for subject in subj_info["subjects"]):
            await lock_watch(session, watch)
            await session.execute(
                update(MetricObservation)
                .where(
                    MetricObservation.watch_id == watch.id,
                    MetricObservation.version == ver.version,
                    MetricObservation.scope_hash == ver.scope_hash,
                    MetricObservation.period_end == eff_period,
                    MetricObservation.is_superseded.is_(False),
                    MetricObservation.gate_status.in_(("source_unavailable", "permission_revoked")),
                )
                .values(
                    is_superseded=True,
                    superseded_reason="数据源连接或权限恢复后已完成逐对象重查",
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            watch.last_error = None
            await session.commit()

        subject_results: list[dict[str, Any]] = []
        triggered_subjects: list[dict[str, Any]] = []
        overall_result: dict[str, Any] | None = None
        total_notif = 0
        for subj in subj_info["subjects"]:
            s_series = overall_series if subj.is_overall else grouped_series.get(subj.scope_hash, [])
            s_out = await execute_watch_check(
                session,
                watch_id=watch.id,
                target_period=eff_period,
                trigger_kind=trigger_kind,
                trigger_ref=trigger_ref,
                as_of_dt=now,
                principal=eff_principal,
                run_diagnosis_inline=run_diagnosis_inline,
                backfill_missing_periods=backfill_missing_periods,
                _cascade_depth=_cascade_depth,
                _expected_version=_expected_version,
                _subject_override=subj,
                _prefetched_series=s_series,
                planner_fn=planner_fn,
                narrative_fn=narrative_fn,
                sender_fn=sender_fn,
            )
            total_notif += int(s_out.get("notifications_sent") or 0)
            s_summary = {
                "scope": dict(subj.scope),
                "scope_hash": subj.scope_hash,
                "scope_label": subj.scope_label,
                "is_overall": subj.is_overall,
                "is_new_object": subj.is_new_object,
                "gate_status": (s_out.get("observation") or {}).get("gate_status", s_out.get("status")),
                "deduplicated": bool(s_out.get("deduplicated")),
                "observation": s_out.get("observation"),
                "incident_id": s_out.get("incident_id"),
                "diagnosis_run_id": s_out.get("diagnosis_run_id"),
            }
            if subj.is_overall:
                overall_result = s_summary
            else:
                subject_results.append(s_summary)
            obs_d = s_out.get("observation") or {}
            if obs_d.get("breached") or s_out.get("status") == "breached":
                triggered_subjects.append(s_summary)

        return {
            "ok": True,
            "deduplicated": all(sr["deduplicated"] for sr in subject_results)
            and (overall_result is None or bool(overall_result["deduplicated"])),
            "monitoring_mode": target_cfg["mode"],
            "status": "breached" if triggered_subjects else (overall_result["gate_status"] if overall_result else "normal"),
            "watch_id": watch.id,
            "version": ver.version,
            "period": eff_period,
            "subject_count": len(subject_results),
            "overall_result": overall_result,
            "subject_results": subject_results,
            "triggered_subjects": triggered_subjects,
            "pending_new_objects": subj_info["pending_new_objects"],
            "object_snapshot_version": subj_info["snapshot_version"],
            "incident_id": triggered_subjects[0]["incident_id"] if triggered_subjects else None,
            "notifications_sent": total_notif,
        }

    # Single-subject execution (legacy `overall` OR one resolved subject from `per_object`/`both`)
    active_scope = dict(_subject_override.scope) if _subject_override is not None else eff_scope
    active_scope_hash = _subject_override.scope_hash if _subject_override is not None else ver.scope_hash
    active_scope_label = _subject_override.scope_label if _subject_override is not None else scope_label

    if _prefetched_series is not None:
        series = list(_prefetched_series)
    else:
        try:
            _, _, series = await fetch_metric_series(
                session,
                metric_key=ver.metric_key,
                scope=active_scope,
                grain=ver.grain or "day",
                date_from=from_iso,
                date_to=eff_period[:10],
                entities=all_entities,
                calendar_tags=ver.calendar_tags or {},
            )
        except Exception as exc:  # noqa: BLE001 - network / datasource disconnect NEVER fabricates a drop!
            logger.warning("数据源连接或查询失败（watch=%s period=%s）: %s", watch.id, eff_period, exc)
            return await _record_blocked_gate_observation(
                session,
                watch=watch,
                ver=ver,
                eff_period=eff_period,
                now=now,
                gate_status="source_unavailable",
                error_msg=f"数据源连接或查询中断（{type(exc).__name__}），已阻断判定，不视为业务下降",
                unit=str(metric.unit or ""),
                trigger_kind=trigger_kind,
                trigger_ref=trigger_ref,
                scope_payload=active_scope,
                scope_hash=active_scope_hash,
            )
    by_p = {p.period: p for p in series}
    target_pt = by_p.get(eff_period)
    target_val = target_pt.value if target_pt is not None else None

    # 4. Read prior streak state from latest earlier non-superseded observation strictly for `active_scope_hash`!
    previous_stmt = (
        select(MetricObservation)
        .where(
            MetricObservation.watch_id == watch.id,
            MetricObservation.scope_hash == active_scope_hash,
            MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False),
            MetricObservation.period_end < eff_period,
        )
        .order_by(
            MetricObservation.period_end.desc(),
            (MetricObservation.version == ver.version).desc(),
            MetricObservation.observed_at.desc(),
            MetricObservation.id.desc(),
        )
        .limit(1)
    )
    prev_obs = await session.scalar(previous_stmt)

    # Optional bounded gap backfill when requested (rebuilds accurate streak after scheduler outage/pause)
    should_backfill = (backfill_missing_periods or bool(r_cfg.get("auto_backfill_gaps", False))) and _cascade_depth == 0
    if should_backfill and prev_obs is not None:
        cal_policy = extract_full_calendar_policy(r_cfg, b_cfg, calendar_ref=ver.calendar_ref)
        inter = iter_intermediate_periods(prev_obs.period_end, eff_period, ver.grain or "day")
        missed_to_fill = [
            p
            for p in inter
            if not is_explicitly_skipped_period(
                p,
                grain=ver.grain or "day",
                calendar_tags=ver.calendar_tags or {},
                skip_calendar_tags=cal_policy["skip_calendar_tags"],
                skip_weekends=cal_policy["skip_weekends"],
                non_working_days=cal_policy["non_working_days"],
                non_working_dates=cal_policy["non_working_dates"],
                calendar_ref=cal_policy["calendar_ref"],
            )
        ]
        if 0 < len(missed_to_fill) <= 14:
            for mp in missed_to_fill:
                await execute_watch_check(
                    session,
                    watch_id=watch.id,
                    target_period=mp,
                    trigger_kind="gap_backfill",
                    trigger_ref=f"backfill:{eff_period}",
                    as_of_dt=now,
                    principal=eff_principal,
                    run_diagnosis_inline=False,
                    backfill_missing_periods=False,
                    _cascade_depth=_cascade_depth + 1,
                    _expected_version=_expected_version,
                    _subject_override=_subject_override,
                    _prefetched_series=([p for p in series if p.period <= mp] if _prefetched_series is not None else None),
                )
            prev_obs = await session.scalar(previous_stmt)

    same_rule_sig = True
    if prev_obs is not None and prev_obs.version != ver.version:
        prev_ver = (
            await session.execute(
                select(MetricWatchVersion).where(
                    MetricWatchVersion.watch_id == watch.id,
                    MetricWatchVersion.version == prev_obs.version,
                )
            )
        ).scalar_one_or_none()
        same_rule_sig = (
            prev_ver is not None
            and version_continuity_signature(prev_ver) == version_continuity_signature(ver)
        )

    prev_breach = int(prev_obs.consecutive_breach_count or 0) if prev_obs else 0
    prev_recover = int(prev_obs.consecutive_recover_count or 0) if prev_obs else 0
    # A correction must see the episode state *before* the corrected
    # period, not an incident opened by that period or one in the future.
    episode_active = False
    if prev_obs is not None and same_rule_sig:
        active = (prev_obs.rule_eval or {}).get("episode_active")
        if active is None:  # pre-upgrade history and transient read failures
            last_transition = await session.scalar(
                previous_stmt.where(
                    MetricObservation.version == prev_obs.version,
                    MetricObservation.gate_status.in_(("breached", "recovered")),
                )
            )
            episode_active = bool(last_transition and last_transition.breached)
        else:
            episode_active = bool(active)

    # 5-7. Unified shared evaluation & Data Quality Gate (100% identical to historical replay!)
    p_eval = await evaluate_watch_period(
        session,
        ver=ver,
        metric=metric,
        source=source,
        eff_scope=active_scope,
        target_period=eff_period,
        series=series,
        entities=all_entities,
        prev_period=prev_obs.period_end if prev_obs else None,
        prev_gate_status=prev_obs.gate_status if prev_obs else None,
        prev_breach=prev_breach,
        prev_recover=prev_recover,
        has_active_incident=episode_active,
        same_rule_signature=same_rule_sig,
        run_reconciliation=True,
        as_of_dt=now,
    )
    eval_res = p_eval.eval_res
    rec_report = p_eval.reconciliation
    quality_blocked = p_eval.quality_blocked
    quality_block_reason = p_eval.quality_block_reason
    quality_status = p_eval.quality_status
    trust_level = p_eval.trust_level

    # 8. Deterministic input_digest & duplicate / late-revision superseding (strictly scoped by active_scope_hash!)
    t_calc = rec_report.target if rec_report is not None else None
    input_digest = _compute_input_digest(
        watch_id=watch.id,
        version=ver.version,
        scope_hash=active_scope_hash,
        period_end=eff_period,
        definition_hash=ver.definition_hash,
        metric_value=target_val,
        base_period=eval_res.actual_base_period,
        base_value=eval_res.actual_base_value,
        quality_status=quality_status,
        trust_level=trust_level,
        row_count=t_calc.row_count if t_calc else None,
        numerator=str(t_calc.numerator) if (t_calc and t_calc.numerator is not None) else None,
        denominator=str(t_calc.denominator) if (t_calc and t_calc.denominator is not None) else None,
        deduction=str(t_calc.deduction) if (t_calc and t_calc.deduction is not None) else None,
        observed_sub_grains=list(t_calc.observed_sub_grains) if (t_calc and t_calc.observed_sub_grains) else None,
        gate_status=eval_res.gate_status,
        consecutive_breach_count=eval_res.consecutive_breach_count,
        consecutive_recover_count=eval_res.consecutive_recover_count,
    )

    # Source reads are complete. Serialize only the small publication
    # transaction and reject an obsolete predecessor rather than merging
    # streaks computed against different revisions.
    await lock_watch(session, watch)
    current_prev = await session.scalar(previous_stmt)
    if (current_prev.id if current_prev else None) != (prev_obs.id if prev_obs else None):
        await session.rollback()
        raise ValueError("前序观察已修订，请重新检查当前统计期")

    needs_diag = bool(eval_res.triggered and eval_res.actual_base_period is not None and not quality_blocked)
    diag_status = (
        "pending"
        if needs_diag
        else (
            "skipped_quality"
            if (quality_blocked or eval_res.gate_status in ("missing_data", "delayed_data", "data_quality_blocked"))
            else "not_needed"
        )
    )

    revision = await publish_observation(
        session, watch, now=now,
        id=new_id(),
        version=ver.version,
        scope_hash=active_scope_hash,
        scope_payload=dict(active_scope),
        period_start=eff_period,
        period_end=eff_period,
        base_period=eval_res.actual_base_period,
        input_digest=input_digest,
        data_version_ref=f"def:{ver.definition_hash[:12]}",
        trigger_kind=trigger_kind,
        trigger_ref=trigger_ref,
        metric_value=eval_res.value,
        base_value=eval_res.actual_base_value,
        expected_value=eval_res.expected_value,
        actual_base_value=eval_res.actual_base_value,
        delta_vs_expected=eval_res.delta_vs_expected,
        delta_vs_actual_base=eval_res.delta_vs_actual_base,
        pct_change_vs_expected=eval_res.pct_change_vs_expected,
        unit=str(metric.unit or ""),
        quality_status=quality_status,
        trust_level=trust_level,
        gate_status=eval_res.gate_status,
        breached=bool(eval_res.triggered),
        consecutive_breach_count=eval_res.consecutive_breach_count,
        consecutive_recover_count=eval_res.consecutive_recover_count,
        diagnosis_status=diag_status,
        attempts=0,
        max_attempts=3,
        is_superseded=False,
        superseded_reason=None,
        is_replay=False,
        rule_eval=dict(
            eval_res.to_dict(),
            episode_active=bool(eval_res.triggered or (episode_active and not eval_res.recovered)),
        ),
        quality_summary=rec_report.to_dict() if rec_report is not None else {},
        last_error=quality_block_reason or None,
        observed_at=now,
        created_at=now,
        updated_at=now,
    )
    obs = revision.row
    prior_same_period = revision.previous
    if target_val is not None and (watch.watermark_period is None or eff_period >= watch.watermark_period):
        watch.watermark_period = eff_period
    if revision.reused:
        existing_incident = await incident_for_observation(session, obs)
        await session.commit()
        return {
            "ok": True,
            "deduplicated": True,
            "status": "duplicate_observation_reused",
            "watch_id": watch.id,
            "observation": serialize_observation(obs),
            "incident_id": existing_incident.id if existing_incident else None,
            "diagnosis_run_id": obs.diagnosis_run_id,
            "notifications_sent": 0,
        }

    incident: MetricIncident | None = None
    notify_decision = None
    if revision.previous_result is not None:
        incident = await record_superseded_on_incident(
            session,
            watch_id=watch.id,
            old_obs=revision.previous_result,
            new_obs=obs,
            reason=f"统计期 {eff_period} 取数修订，按新观察重新核算有效异常期数",
            actor=actor_label,
        )

    if eval_res.triggered and incident is None:
        incident, _ = await record_breach_on_incident(
            session,
            watch=watch,
            ver=ver,
            obs=obs,
            eval_res=eval_res,
            scope_label=active_scope_label,
            actor=actor_label,
        )
    elif eval_res.recovered and incident is None:
        incident = await record_recovery_on_incident(
            session,
            watch=watch,
            obs=obs,
            eval_res=eval_res,
            actor=actor_label,
        )
        if incident is not None:
            notify_decision = await evaluate_and_dispatch_notification(
                session,
                watch=watch,
                ver=ver,
                incident=incident,
                event_kind="incident.recovered",
                period=eff_period,
                trust_level=trust_level,
                is_replay=False,
                sender_fn=sender_fn,
            )

    await session.commit()

    # A corrected value can be a later baseline even when the immediately
    # following period is unchanged. Keep walking the streak while it changes;
    # beyond convergence only revisit dates that could read the corrected data.
    downstream_reevaluated: list[str] = []
    if _cascade_depth == 0:
        later = (
            select(MetricObservation.period_end)
            .where(
                MetricObservation.watch_id == watch.id,
                MetricObservation.version == ver.version,
                MetricObservation.scope_hash == active_scope_hash,
                MetricObservation.is_replay.is_(False),
                MetricObservation.is_superseded.is_(False),
            )
            .distinct()
            .order_by(MetricObservation.period_end)
            .limit(32)
        )
        baseline_kind = b_cfg.get("kind") or "same_weekday_median"
        through = t_date + timedelta(days=lookback_days)
        cursor = eff_period
        streak_changed = True
        while True:
            page = list(await session.scalars(later.where(MetricObservation.period_end > cursor)))
            if not page:
                break
            for period in page:
                cursor = period
                if not streak_changed:
                    day = date.fromisoformat(period[:10])
                    if day > through:
                        break
                    if baseline_kind == "same_weekday_prev_week" and (day - t_date).days != 7:
                        continue
                    if baseline_kind == "same_weekday_median" and day.weekday() != t_date.weekday():
                        continue
                casc = await execute_watch_check(
                    session,
                    watch_id=watch.id,
                    target_period=period,
                    trigger_kind="cascade_reeval",
                    trigger_ref=f"cascade_from:{eff_period}",
                    as_of_dt=now,
                    principal=eff_principal,
                    run_diagnosis_inline=False,
                    backfill_missing_periods=False,
                    _cascade_depth=1,
                    _expected_version=_expected_version,
                    _subject_override=_subject_override,
                )
                streak_changed = not casc.get("deduplicated")
                if streak_changed:
                    downstream_reevaluated.append(period)
            if len(page) < 32 or (not streak_changed and date.fromisoformat(cursor[:10]) > through):
                break

    # 9. Inline or deferred diagnosis execution (normal periods skip completely -> 0 LLM/query cost!)
    diagnosis_report: dict[str, Any] | None = None
    if needs_diag and run_diagnosis_inline and obs.diagnosis_status == "pending":
        claimed = await claim_specific_observation(session, obs.id, worker_id=f"inline:{actor_label}")
        if claimed:
            diag_out = await process_claimed_observation(
                session,
                obs.id,
                principal=eff_principal,
                planner_fn=planner_fn,
                narrative_fn=narrative_fn,
                sender_fn=sender_fn,
            )
            diagnosis_report = diag_out.get("diagnosis_report")
            notify_decision = diag_out.get("notification")
            await session.refresh(obs)

    return {
        "ok": True,
        "deduplicated": False,
        "status": eval_res.gate_status,
        "watch_id": watch.id,
        "version": ver.version,
        "period": eff_period,
        "superseded_observation_id": prior_same_period.id if prior_same_period else None,
        "downstream_reevaluated": downstream_reevaluated,
        "observation": serialize_observation(obs),
        "rule_eval": eval_res.to_dict(),
        "incident_id": incident.id if incident else None,
        "diagnosis_run_id": obs.diagnosis_run_id,
        "diagnosis_report": diagnosis_report,
        "notification": notify_decision.to_dict() if hasattr(notify_decision, "to_dict") else notify_decision,
        "notifications_sent": (1 if (notify_decision and getattr(notify_decision, "sent", False)) else 0),
    }


# ---------------------------------------------------------------------------
# Atomic Multi-Process Claiming, Crash Recovery, Retry & Timeout Execution
# ---------------------------------------------------------------------------


async def claim_specific_observation(
    session: AsyncSession,
    observation_id: str,
    *,
    worker_id: str | None = None,
    lease_seconds: int = 120,
    now: datetime | None = None,
) -> bool:
    """Atomically claim one pending / retryable / lease-expired observation."""
    ref_now = now or utcnow()
    lease_until = ref_now + timedelta(seconds=lease_seconds)
    owner = (worker_id or current_owner())[:120]

    res = await session.execute(
        update(MetricObservation)
        .where(
            MetricObservation.id == observation_id,
            MetricObservation.is_replay.is_(False),
            MetricObservation.is_superseded.is_(False),
            or_(
                MetricObservation.diagnosis_status == "pending",
                (
                    (MetricObservation.diagnosis_status == "retryable")
                    & or_(MetricObservation.next_retry_at.is_(None), MetricObservation.next_retry_at <= ref_now)
                ),
                (
                    MetricObservation.diagnosis_status.in_(("claimed", "running"))
                    & MetricObservation.lease_until.is_not(None)
                    & (MetricObservation.lease_until <= ref_now)
                ),
            ),
        )
        .values(
            diagnosis_status="claimed",
            claim_owner=owner,
            lease_until=lease_until,
            attempts=MetricObservation.attempts + 1,
            updated_at=ref_now,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return res.rowcount == 1


async def claim_pending_observations(
    session: AsyncSession,
    *,
    worker_id: str | None = None,
    lease_seconds: int = 120,
    limit: int = 10,
    now: datetime | None = None,
) -> list[str]:
    """Claim up to `limit` pending, due-retry, or lease-expired (crashed) observations atomically."""
    ref_now = now or utcnow()
    candidates = list(
        (
            await session.execute(
                select(MetricObservation.id)
                .where(
                    MetricObservation.is_replay.is_(False),
                    MetricObservation.is_superseded.is_(False),
                    or_(
                        MetricObservation.diagnosis_status == "pending",
                        (
                            (MetricObservation.diagnosis_status == "retryable")
                            & or_(MetricObservation.next_retry_at.is_(None), MetricObservation.next_retry_at <= ref_now)
                        ),
                        (
                            MetricObservation.diagnosis_status.in_(("claimed", "running"))
                            & MetricObservation.lease_until.is_not(None)
                            & (MetricObservation.lease_until <= ref_now)
                        ),
                    ),
                )
                .order_by(MetricObservation.observed_at.asc())
                .limit(limit)
            )
        ).scalars().all()
    )
    claimed_ids: list[str] = []
    for oid in candidates:
        if await claim_specific_observation(session, oid, worker_id=worker_id, lease_seconds=lease_seconds, now=ref_now):
            claimed_ids.append(oid)
    return claimed_ids


async def process_claimed_observation(
    session: AsyncSession,
    observation_id: str,
    *,
    principal: Any = None,
    now: datetime | None = None,
    planner_fn: Callable[[dict[str, Any]], Awaitable[Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    narrative_fn: Callable[[dict[str, Any]], Awaitable[str] | str] | None = None,
    sender_fn: Callable[[dict[str, Any], dict[str, Any]], Awaitable[bool] | bool] | None = None,
) -> dict[str, Any]:
    """Execute bounded diagnosis for a claimed observation with timeout, retry & pause re-check."""
    obs = await session.get(MetricObservation, observation_id, populate_existing=True)
    if obs is None:
        return {"ok": False, "status": "not_found"}

    owned = (
        MetricObservation.id == observation_id,
        MetricObservation.attempts == obs.attempts,
        MetricObservation.claim_owner == obs.claim_owner,
        MetricObservation.is_superseded.is_(False),
        MetricObservation.is_replay.is_(False),
    )
    started = await session.execute(
        update(MetricObservation)
        .where(
            *owned,
            MetricObservation.diagnosis_status == "claimed",
            MetricObservation.lease_until > (now or utcnow()),
        )
        .values(diagnosis_status="running")
        .execution_options(synchronize_session=False)
    )
    if started.rowcount != 1:
        await session.commit()
        return {"ok": False, "status": "stale_claim"}
    await session.refresh(obs)
    watch = await session.get(MetricWatch, obs.watch_id, populate_existing=True)
    ver = (
        await session.execute(
            select(MetricWatchVersion).where(
                MetricWatchVersion.watch_id == obs.watch_id,
                MetricWatchVersion.version == obs.version,
            )
        )
    ).scalar_one_or_none()
    if watch is None or ver is None:
        obs.diagnosis_status = "failed"
        obs.last_error = "关联监控任务或版本不存在"
        await session.commit()
        return {"ok": False, "status": "failed"}

    # Re-check watch paused/archived status BEFORE launching expensive queries
    if watch.state in ("paused", "archived") or (watch.active_version or watch.latest_version) != obs.version:
        obs.diagnosis_status = "skipped_quality"
        obs.last_error = "任务暂停、归档或生效版本变化，已中止待执行归因"
        obs.lease_until = None
        await session.commit()
        return {"ok": False, "status": "aborted_watch_paused"}

    await session.commit()

    async def retain_claim() -> MetricObservation | None:
        # A different process may have reclaimed the lease or a correction may
        # have superseded this row while the remote queries were in flight.
        result = await session.execute(
            update(MetricObservation)
            .where(*owned, MetricObservation.diagnosis_status == "running")
            .values(lease_until=None)
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            await session.commit()
            return None
        return await session.get(MetricObservation, observation_id, populate_existing=True)

    budget_cfg = dict(ver.budget_config or {})
    max_seconds = max(5.0, opt_float(budget_cfg, "max_seconds", 60.0))
    max_hops = max(0, opt_int(budget_cfg, "max_hops", 1))
    max_llm_calls = max(0, opt_int(budget_cfg, "max_llm_calls", 3))
    inv_mode = str(budget_cfg.get("investigation_mode") or ("deterministic" if max_llm_calls == 0 else "ai_assisted")).strip().lower()
    if max_llm_calls == 0:
        inv_mode = "deterministic"

    try:
        eff_principal = await _resolve_watch_principal(session, ver, explicit_principal=principal)
        t_date = date.fromisoformat(obs.period_end[:10])
        _ver_rc = ver.rule_config or {}
        _frozen_ev_pol = (
            dict(_ver_rc["_frozen_event_policy"])
            if ("_frozen_event_policy" in _ver_rc and isinstance(_ver_rc.get("_frozen_event_policy"), Mapping))
            else None
        )
        _frozen_ev_meta = (
            dict(_ver_rc["_frozen_event_policy_meta"])
            if isinstance(_ver_rc.get("_frozen_event_policy_meta"), Mapping)
            else None
        )
        diag_req = DiagnosisRequest(
            metric_key=ver.metric_key,
            base_period=obs.base_period,
            target_period=obs.period_end,
            scope=dict(obs.scope_payload or ver.scope or {}),
            mode="diagnose",
            time_grain=ver.grain or "day",
            timezone=ver.timezone or "Asia/Shanghai",
            as_of_date=(t_date + timedelta(days=1)),
            force_drill=False,
            trusted_watch_gate={
                "watch_id": watch.id,
                "watch_version": ver.version,
                "observation_id": obs.id,
                "breached": True,
                "gate_status": obs.gate_status,
            },
            max_object_hops=max_hops,
            allow_proposed=False,
            reconcile_spec=ver.reconcile_spec,
            calendar_tags=ver.calendar_tags or None,
            base_definition_hash=ver.definition_hash,
            require_verified_trust=bool(ver.require_verified_trust),
            frozen_event_policy=_frozen_ev_pol,
            frozen_event_policy_meta=_frozen_ev_meta,
            principal=eff_principal,
            origin_kind="monitoring_watch",
            narrative_fn=(None if max_llm_calls == 0 else narrative_fn),
            investigation_config={
                "enabled": True,
                "mode": inv_mode,
                "budget": budget_cfg,
                "planner_fn": (None if max_llm_calls == 0 else planner_fn),
            },
        )
        diagnosis_report = await asyncio.wait_for(
            execute_metric_diagnosis(session, diag_req),
            timeout=max_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - retryable with exponential backoff
        err_now = now or utcnow()
        await session.rollback()
        obs = await retain_claim()
        if obs is None:
            return {"ok": False, "status": "stale_claim"}
        if obs.attempts < obs.max_attempts:
            backoff_s = min(600, 30 * (2 ** max(0, obs.attempts - 1)))
            obs.diagnosis_status = "retryable"
            obs.next_retry_at = err_now + timedelta(seconds=backoff_s)
        else:
            obs.diagnosis_status = "failed"
            obs.next_retry_at = None
        obs.lease_until = None
        obs.last_error = f"{type(exc).__name__}: {exc}"
        obs.updated_at = err_now
        await session.commit()
        return {"ok": False, "status": obs.diagnosis_status, "error": obs.last_error}

    # Re-fetch after diagnosis to verify watch was not paused mid-flight
    obs = await retain_claim()
    if obs is None:
        return {"ok": False, "status": "stale_claim"}
    await session.refresh(watch)
    if watch.state in ("paused", "archived") or (watch.active_version or watch.latest_version) != obs.version:
        obs.diagnosis_status = "skipped_quality"
        obs.last_error = "诊断期间监控状态或生效版本已变化，未发布结果"
        await session.commit()
        return {"ok": False, "status": "stale_watch"}
    obs.diagnosis_run_id = str(diagnosis_report.get("diagnosis_run_id") or "")
    obs.run_id = obs.diagnosis_run_id
    obs.diagnosis_status = (
        "skipped_quality"
        if diagnosis_report.get("status") == "blocked_by_data_quality"
        else "completed"
    )
    obs.lease_until = None
    obs.last_error = None
    obs.updated_at = utcnow()

    inc = await incident_for_observation(session, obs)
    notify_dec = None
    if inc is not None and inc.latest_observation_id == obs.id and inc.state not in ("closed", "rejected"):
        await attach_diagnosis_to_incident(
            session,
            incident=inc,
            obs=obs,
            diagnosis_report=diagnosis_report,
            actor="monitoring_worker",
        )
        notify_dec = await evaluate_and_dispatch_notification(
            session,
            watch=watch,
            ver=ver,
            incident=inc,
            event_kind="incident.diagnosed",
            period=obs.period_end,
            trust_level=obs.trust_level,
            is_replay=False,
            sender_fn=sender_fn,
        )

    await session.commit()
    return {
        "ok": True,
        "status": obs.diagnosis_status,
        "observation_id": obs.id,
        "diagnosis_run_id": obs.diagnosis_run_id,
        "diagnosis_report": diagnosis_report,
        "incident_id": inc.id if inc else None,
        "notification": notify_dec.to_dict() if notify_dec else None,
    }


# ---------------------------------------------------------------------------
# Integration Hook for Existing Scheduler (`app/scheduler/loop.py:process_due`)
# ---------------------------------------------------------------------------


async def _claim_due_watch(watch_id: str, claimed_at: datetime, upcoming: datetime | None) -> bool:
    """Atomic CAS schedule advance on `metric_watches.next_check_at` (multi-process safe)."""
    async with SessionLocal() as session:
        res = await session.execute(
            update(MetricWatch)
            .where(
                MetricWatch.id == watch_id,
                MetricWatch.state.in_(("shadow", "active")),
                MetricWatch.next_check_at == claimed_at,
            )
            .values(next_check_at=upcoming, updated_at=MetricWatch.updated_at)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        return res.rowcount == 1


async def monitoring_scheduler_tick(now: datetime | None = None) -> list[str]:
    """One scheduler tick for continuous metric watches (plugged into `app.scheduler.loop.process_due`).

    1. Claims cron-due watches (`state in ('shadow', 'active')` & `next_check_at <= now`).
    2. Scans recent data-update `TriggerEvent`s (`table.version`, `source.changed`) for event-driven watches.
    3. Claims & processes pending, retryable, and lease-expired (crash-recovered) observations.
    """
    ref_now = now or utcnow()
    handled: list[str] = []

    # 1. Cron-scheduled watches
    async with SessionLocal() as session:
        due_watches = (
            await session.execute(
                select(MetricWatch.id, MetricWatch.next_check_at, MetricWatch.active_version)
                .where(
                    MetricWatch.state.in_(("shadow", "active")),
                    MetricWatch.next_check_at.is_not(None),
                    MetricWatch.next_check_at <= ref_now,
                )
                .order_by(MetricWatch.next_check_at.asc())
                .limit(25)
            )
        ).all()

    for wid, claimed_at, active_ver in due_watches:
        try:
            async with SessionLocal() as session:
                ver = (
                    await session.execute(
                        select(MetricWatchVersion).where(
                            MetricWatchVersion.watch_id == wid,
                            MetricWatchVersion.version == active_ver,
                        )
                    )
                ).scalar_one_or_none()
                upcoming = (
                    _compute_next_check_at(
                        ver.schedule_config,
                        ver.timezone,
                        now=ref_now,
                        rule_config=ver.rule_config,
                        baseline_config=ver.baseline_config,
                        calendar_ref=ver.calendar_ref or "",
                        calendar_tags=ver.calendar_tags or {},
                    )
                    if ver is not None
                    else None
                )
            if not await _claim_due_watch(wid, claimed_at, upcoming):
                continue
            async with SessionLocal() as session:
                await asyncio.wait_for(
                    execute_watch_check(
                        session,
                        watch_id=wid,
                        _expected_version=active_ver,
                        trigger_kind="scheduled",
                        trigger_ref=f"cron:{claimed_at.isoformat()}",
                        as_of_dt=ref_now,
                        run_diagnosis_inline=False,  # Decoupled: picked up immediately by claim step below
                    ),
                    timeout=45.0,
                )
                handled.append(f"watch:{wid}")
        except Exception:  # noqa: BLE001 - single watch error never halts scheduler loop
            logger.exception("指标监控任务 %s 定时检查失败", wid)

    # 2. Data-update triggered watches (reusing existing `trigger_events` table with 24h outage window & event dedupe!)
    since = ref_now - timedelta(hours=24)
    async with SessionLocal() as session:
        recent_events = list(
            (
                await session.execute(
                    select(TriggerEvent)
                    .where(
                        TriggerEvent.event.in_(("table.version", "source.changed")),
                        TriggerEvent.occurred_at >= since,
                    )
                    .order_by(TriggerEvent.occurred_at.asc())
                    .limit(100)
                )
            ).scalars().all()
        )
        if recent_events:
            src_ids = {ev.subject_id for ev in recent_events if ev.subject_id}
            active_watches = list(
                (
                    await session.execute(
                        select(MetricWatch)
                        .where(MetricWatch.state.in_(("shadow", "active")), MetricWatch.active_version.is_not(None))
                    )
                ).scalars().all()
            )
            for w in active_watches:
                ver = (
                    await session.execute(
                        select(MetricWatchVersion).where(
                            MetricWatchVersion.watch_id == w.id,
                            MetricWatchVersion.version == w.active_version,
                        )
                    )
                ).scalar_one_or_none()
                if ver is None or ver.source_id not in src_ids:
                    continue
                if not bool((ver.schedule_config or {}).get("on_data_update", False)):
                    continue
                matching_events = [e for e in recent_events if e.subject_id == ver.source_id]
                if not matching_events:
                    continue
                cand_refs = [f"{e.event}:{e.id}" for e in matching_events]
                already_handled = set(
                    (
                        await session.execute(
                            select(MetricObservation.trigger_ref).where(
                                MetricObservation.watch_id == w.id,
                                MetricObservation.trigger_ref.in_(cand_refs),
                            )
                        )
                    ).scalars().all()
                )
                for ev_hit in matching_events:
                    ev_ref = f"{ev_hit.event}:{ev_hit.id}"
                    if ev_ref in already_handled:
                        continue
                    p_end = (ev_hit.payload or {}).get("period_end") if isinstance(ev_hit.payload, Mapping) else None
                    try:
                        await asyncio.wait_for(
                            execute_watch_check(
                                session,
                                watch_id=w.id,
                                target_period=str(p_end) if p_end else None,
                                trigger_kind="data_event",
                                trigger_ref=ev_ref,
                                as_of_dt=ref_now,
                                run_diagnosis_inline=False,
                            ),
                            timeout=45.0,
                        )
                        already_handled.add(ev_ref)
                        handled.append(f"event:{w.id}:{ev_hit.id[:6]}")
                    except Exception:  # noqa: BLE001
                        logger.exception("指标监控任务 %s 数据更新触发检查失败", w.id)

    # 3. Claim & process pending, retryable, or lease-expired observations (crash recovery!)
    async with SessionLocal() as session:
        claimed_obs_ids = await claim_pending_observations(session, now=ref_now, limit=5)
    for oid in claimed_obs_ids:
        try:
            async with SessionLocal() as session:
                await process_claimed_observation(session, oid, now=ref_now)
                handled.append(f"obs:{oid}")
        except Exception:  # noqa: BLE001
            logger.exception("监控观察 %s 后台归因处理失败", oid)

    return handled
