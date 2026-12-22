"""Read-only historical replay engine (`replay.py`).

Uses the EXACT SAME shared observation evaluation & data-quality gate service
(`app.monitoring.evaluator.evaluate_watch_period`) and subject resolution
(`app.monitoring.subjects.resolve_monitoring_subjects` + `fetch_grouped_metric_series`)
as live monitoring (`worker.py`):
- Supports `overall`, `per_object`, and `both` monitoring modes with a single batched grouped SQL query.
- Strictly prevents future data leakage (at simulated date `t`, baseline receives ONLY `period < t`).
- Official replay defaults to full verification (`run_reconciliation=True`); optional fast rule
  preview (`fast_preview=True` or `run_reconciliation=False`) is explicitly tagged `unverified`.
- NEVER mutates `MetricWatch.watermark_period`, NEVER creates production incidents, NEVER sends notifications.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.engine import QueryLimits, run_query
from app.data.entities import list_entities
from app.data.semantic_metrics import MetricNotFound, compile_metric_sql, get_metric
from app.db.models import DataSource
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.monitoring.diagnose import authorize_diagnosis_access, resolve_diagnosis_scope
from app.monitoring.evaluator import evaluate_watch_period, opt_int
from app.monitoring.policy import SeriesPoint
from app.monitoring.subjects import (
    extract_monitoring_target,
    fetch_grouped_metric_series,
    resolve_monitoring_subjects,
)


def _iter_dates(start_iso: str, end_iso: str) -> list[str]:
    s = date.fromisoformat(start_iso[:10])
    e = date.fromisoformat(end_iso[:10])
    if e < s:
        return []
    out: list[str] = []
    cur = s
    while cur <= e:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


async def fetch_metric_series(
    session: AsyncSession,
    *,
    metric_key: str,
    scope: Mapping[str, Any],
    grain: str,
    date_from: str,
    date_to: str,
    entities: Sequence[Any],
    calendar_tags: Mapping[str, str] | None = None,
) -> tuple[Any, DataSource, list[SeriesPoint]]:
    """Query historical time series for a SemanticMetric within `[date_from, date_to]`."""
    metric = await get_metric(session, metric_key)
    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        raise ValueError(f"指标「{metric_key}」所属数据源不可用")
    sql, _ = compile_metric_sql(
        metric,
        source=source,
        entities=entities,
        date_from=date_from,
        date_to=date_to,
        group_by_date=True,
        time_grain=grain,
        filters=dict(scope) or None,
        limit=500,
    )
    res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=20, max_rows=500))
    cal_map = dict(calendar_tags or {})
    pts: list[SeriesPoint] = []
    for row in res.rows or []:
        if not row or row[0] is None:
            continue
        p = str(row[0]).strip()
        val = float(row[-1]) if row[-1] is not None else None
        pts.append(SeriesPoint(period=p, value=val, calendar_tag=str(cal_map.get(p) or "")))
    pts.sort(key=lambda x: x.period)
    return metric, source, pts


async def _replay_single_subject(
    session: AsyncSession,
    *,
    eval_ver: Any,
    metric: Any,
    source: DataSource,
    subject_scope: Mapping[str, Any],
    raw_series: Sequence[SeriesPoint],
    eval_periods: Sequence[str],
    all_entities: Sequence[Any],
    eff_reconcile: bool,
) -> dict[str, Any]:
    """Run zero-future-leakage replay for one subject's series."""
    prev_period: str | None = None
    prev_gate_status: str | None = None
    prev_breach = 0
    prev_recover = 0
    in_episode = False
    cur_span_start: str | None = None
    cur_span_last: str | None = None
    consecutive_spans: list[dict[str, Any]] = []
    triggered_dates: list[str] = []
    recovery_dates: list[str] = []
    daily_details: list[dict[str, Any]] = []

    insufficient_cnt = 0
    missing_cnt = 0
    quality_blocked_cnt = 0
    recovery_cnt = 0
    estimated_diagnosis_jobs = 0

    for period in eval_periods:
        visible_series = [p for p in raw_series if p.period <= period]
        p_eval = await evaluate_watch_period(
            session,
            ver=eval_ver,
            metric=metric,
            source=source,
            eff_scope=dict(subject_scope),
            target_period=period,
            series=visible_series,
            entities=all_entities,
            prev_period=prev_period,
            prev_gate_status=prev_gate_status,
            prev_breach=prev_breach,
            prev_recover=prev_recover,
            has_active_incident=in_episode,
            same_rule_signature=True,
            run_reconciliation=eff_reconcile,
            as_of_local_date=(date.fromisoformat(period[:10]) + timedelta(days=1)) if len(period) >= 10 else None,
        )
        ev = p_eval.eval_res

        prev_period = period
        prev_gate_status = ev.gate_status
        prev_breach = ev.consecutive_breach_count
        prev_recover = ev.consecutive_recover_count

        if ev.gate_status == "insufficient_history":
            insufficient_cnt += 1
        elif ev.gate_status in ("missing_data", "delayed_data"):
            missing_cnt += 1
        elif ev.gate_status == "data_quality_blocked":
            quality_blocked_cnt += 1

        if ev.triggered:
            triggered_dates.append(period)
            if not in_episode:
                in_episode = True
                cur_span_start = period
                cur_span_last = period
                estimated_diagnosis_jobs += 1
            else:
                cur_span_last = period
                if ev.severity == "critical":
                    estimated_diagnosis_jobs += 1
        elif ev.recovered and in_episode:
            recovery_cnt += 1
            recovery_dates.append(period)
            if cur_span_start and cur_span_last:
                consecutive_spans.append({
                    "start_period": cur_span_start,
                    "end_period": cur_span_last,
                    "recovered_period": period,
                })
            in_episode = False
            cur_span_start = None
            cur_span_last = None

        row_dict = ev.to_dict()
        row_dict["quality_status"] = p_eval.quality_status
        row_dict["trust_level"] = p_eval.trust_level
        daily_details.append(row_dict)

    if in_episode and cur_span_start and cur_span_last:
        consecutive_spans.append({
            "start_period": cur_span_start,
            "end_period": cur_span_last,
            "recovered_period": None,
        })

    return {
        "total_checks": len(eval_periods),
        "breach_count": len(triggered_dates),
        "triggered_dates": triggered_dates,
        "recovery_dates": recovery_dates,
        "consecutive_anomaly_spans": consecutive_spans,
        "insufficient_data_count": insufficient_cnt,
        "missing_data_count": missing_cnt,
        "data_quality_blocked_count": quality_blocked_cnt,
        "recovery_count": recovery_cnt,
        "estimated_diagnosis_jobs": estimated_diagnosis_jobs,
        "daily_details": daily_details,
    }


async def run_watch_replay(
    session: AsyncSession,
    *,
    watch_id: str,
    version: int | None = None,
    start_period: str,
    end_period: str,
    labeled_anomalies: Sequence[str] | None = None,
    run_reconciliation: bool = True,
    fast_preview: bool = False,
    override_rule: Mapping[str, Any] | None = None,
    override_baseline: Mapping[str, Any] | None = None,
    override_target: Mapping[str, Any] | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    """Execute read-only historical replay on a frozen watch version with strict zero-future-leakage.

    Supports `overall`, `per_object`, and `both` monitoring modes using a single batched SQL query.
    """
    watch = await session.get(MetricWatch, watch_id)
    if watch is None:
        raise ValueError(f"找不到监控任务「{watch_id}」")

    ver_num = version if version is not None else (watch.active_version or watch.latest_version)
    if not ver_num:
        raise ValueError("监控任务尚未保存任何不可变配置版本，请先保存版本再执行历史回放")

    ver = (
        await session.execute(
            select(MetricWatchVersion).where(
                MetricWatchVersion.watch_id == watch_id,
                MetricWatchVersion.version == ver_num,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise ValueError(f"监控任务「{watch_id}」不存在版本 v{ver_num}")

    try:
        metric = await get_metric(session, ver.metric_key)
    except MetricNotFound as exc:
        raise ValueError(str(exc)) from exc

    await authorize_diagnosis_access(
        session,
        metric=metric,
        principal=principal,
        require_explicit_when_auth_on=False,
    )

    eff_reconcile = bool(run_reconciliation and not fast_preview)
    all_entities = await list_entities(session)

    # Support read-only what-if rule/baseline/target overrides without mutating DB
    eval_ver: Any = ver
    if override_rule or override_baseline or override_target:
        class _ReplayVersionProxy:
            pass

        proxy = _ReplayVersionProxy()
        for attr in (
            "id",
            "watch_id",
            "version",
            "metric_key",
            "metric_version",
            "source_id",
            "definition_hash",
            "dependency_hash",
            "grain",
            "timezone",
            "scope",
            "scope_hash",
            "calendar_ref",
            "calendar_tags",
            "budget_config",
            "reconcile_spec",
            "schedule_config",
            "execution_principal_ref",
            "notifications",
            "require_verified_trust",
        ):
            setattr(proxy, attr, getattr(ver, attr))
        proxy.baseline_config = {**(ver.baseline_config or {}), **(dict(override_baseline) if override_baseline else {})}
        merged_rule = {**(ver.rule_config or {}), **(dict(override_rule) if override_rule else {})}
        if override_target:
            base_t = extract_monitoring_target(rule_config=merged_rule)
            merged_rule["monitoring_target"] = {**base_t, **dict(override_target)}
        proxy.rule_config = merged_rule
        eval_ver = proxy

    target_cfg = extract_monitoring_target(rule_config=eval_ver.rule_config or {})
    mon_mode = target_cfg["mode"]

    b_cfg = dict(eval_ver.baseline_config or {})
    lookback_days = max(
        opt_int(b_cfg, "lookback_weeks", 8) * 7 + 7,
        opt_int(b_cfg, "lookback_periods", 14) + 7,
        35,
    )
    if str(b_cfg.get("kind") or "") == "yoy_same_period":
        lookback_days = max(lookback_days, 380)

    s_date = date.fromisoformat(start_period[:10])
    e_date = date.fromisoformat(end_period[:10])
    if e_date < s_date:
        raise ValueError("回放结束日期不能早于开始日期")

    source = await session.get(DataSource, metric.source_id)
    if source is None or not source.enabled:
        raise ValueError(f"指标「{ver.metric_key}」所属数据源不可用")
    eff_scope, _ = resolve_diagnosis_scope(
        metric,
        source_name=source.name,
        dialect=source.kind,
        raw_scope=eval_ver.scope or {},
        strict=False,
    )
    warmup_from = (s_date - timedelta(days=lookback_days)).isoformat()

    # 1. Overall-only path (100% backward compatible)
    if mon_mode == "overall":
        _, source, raw_series = await fetch_metric_series(
            session,
            metric_key=eval_ver.metric_key,
            scope=eff_scope,
            grain=eval_ver.grain or "day",
            date_from=warmup_from,
            date_to=end_period[:10],
            entities=all_entities,
            calendar_tags=eval_ver.calendar_tags or {},
        )
        if (eval_ver.grain or "day") == "day":
            eval_periods = _iter_dates(start_period, end_period)
        else:
            eval_periods = [p.period for p in raw_series if start_period <= p.period <= end_period]

        single = await _replay_single_subject(
            session,
            eval_ver=eval_ver,
            metric=metric,
            source=source,
            subject_scope=eff_scope,
            raw_series=raw_series,
            eval_periods=eval_periods,
            all_entities=all_entities,
            eff_reconcile=eff_reconcile,
        )
        triggered_dates = single["triggered_dates"]
        label_eval = _compute_label_eval(labeled_anomalies, triggered_dates)
        return {
            "ok": True,
            "read_only": True,
            "notifications_sent": 0,
            "monitoring_mode": "overall",
            "subject_count": 1,
            "by_subject": [],
            "masked_by_overall_anomalies": [],
            "pending_new_objects": [],
            "object_snapshot_version": target_cfg["object_snapshot_version"],
            "verification_mode": "full_verified" if eff_reconcile else "fast_preview_unverified",
            "reconciliation_executed": eff_reconcile,
            "unverified_warning": (
                None
                if eff_reconcile
                else "当前为快速规则预览模式（未执行数据质量与口径核验），结果仅用于阈值初筛，不得作为正式启用验收依据。"
            ),
            "what_if_override": bool(override_rule or override_baseline or override_target),
            "watch_id": watch.id,
            "watch_name": watch.name,
            "version": ver.version,
            "metric_key": ver.metric_key,
            "scope": dict(eff_scope),
            "start_period": start_period,
            "end_period": end_period,
            **single,
            "label_evaluation": label_eval,
        }

    # 2. Per-object or Both mode: resolve subjects + single batched grouped query!
    subj_info = await resolve_monitoring_subjects(
        session,
        metric=metric,
        source=source,
        base_scope=eff_scope,
        target_cfg=target_cfg,
        entities=all_entities,
        date_from=warmup_from,
        date_to=end_period[:10],
        principal=principal,
    )
    split_dims = subj_info["split_dims"]
    grouped_series = (
        await fetch_grouped_metric_series(
            metric=metric,
            source=source,
            base_scope=eff_scope,
            split_dims=split_dims,
            grain=eval_ver.grain or "day",
            date_from=warmup_from,
            date_to=end_period[:10],
            entities=all_entities,
            calendar_tags=eval_ver.calendar_tags or {},
        )
        if split_dims
        else {}
    )
    overall_series: list[SeriesPoint] = []
    if mon_mode == "both" or not split_dims:
        _, _, overall_series = await fetch_metric_series(
            session,
            metric_key=eval_ver.metric_key,
            scope=eff_scope,
            grain=eval_ver.grain or "day",
            date_from=warmup_from,
            date_to=end_period[:10],
            entities=all_entities,
            calendar_tags=eval_ver.calendar_tags or {},
        )

    if (eval_ver.grain or "day") == "day":
        eval_periods = _iter_dates(start_period, end_period)
    else:
        all_p = {
            pt.period
            for pts in [*grouped_series.values(), overall_series]
            for pt in pts
            if start_period <= pt.period <= end_period
        }
        eval_periods = sorted(all_p)

    overall_res: dict[str, Any] | None = None
    by_subject: list[dict[str, Any]] = []
    for subj in subj_info["subjects"]:
        s_pts = overall_series if subj.is_overall else grouped_series.get(subj.scope_hash, [])
        res = await _replay_single_subject(
            session,
            eval_ver=eval_ver,
            metric=metric,
            source=source,
            subject_scope=subj.scope,
            raw_series=s_pts,
            eval_periods=eval_periods,
            all_entities=all_entities,
            eff_reconcile=eff_reconcile,
        )
        entry = {
            "scope": dict(subj.scope),
            "scope_hash": subj.scope_hash,
            "scope_label": subj.scope_label,
            "is_overall": subj.is_overall,
            "is_new_object": subj.is_new_object,
            **res,
        }
        if subj.is_overall:
            overall_res = entry
        else:
            by_subject.append(entry)

    # Identify anomalies masked by overall aggregate!
    masked_by_overall: list[dict[str, Any]] = []
    if overall_res is not None:
        overall_by_p = {str(d["period"]): d for d in overall_res["daily_details"]}
        for s_entry in by_subject:
            for d in s_entry["daily_details"]:
                if d.get("triggered"):
                    ov = overall_by_p.get(str(d["period"])) or {}
                    if not ov.get("triggered"):
                        masked_by_overall.append({
                            "period": d["period"],
                            "scope": dict(s_entry["scope"]),
                            "scope_label": s_entry["scope_label"],
                            "object_value": d.get("value"),
                            "object_expected": d.get("expected_value"),
                            "object_delta": d.get("delta_vs_expected"),
                            "overall_value": ov.get("value"),
                            "overall_expected": ov.get("expected_value"),
                            "overall_gate_status": ov.get("gate_status"),
                        })

    # Aggregate summary metrics across objects (using overall_res daily_details for chart default when `both`,
    # or top breached object's daily_details when `per_object`)
    all_trig_dates = sorted({dt for s in by_subject for dt in s["triggered_dates"]})
    all_recov_dates = sorted({dt for s in by_subject for dt in s["recovery_dates"]})
    total_checks = sum(s["total_checks"] for s in by_subject) + (overall_res["total_checks"] if overall_res else 0)
    total_breaches = sum(s["breach_count"] for s in by_subject)
    total_insuff = sum(s["insufficient_data_count"] for s in by_subject)
    total_missing = sum(s["missing_data_count"] for s in by_subject)
    total_qblocked = sum(s["data_quality_blocked_count"] for s in by_subject)
    total_recov = sum(s["recovery_count"] for s in by_subject)
    total_est_diag = sum(s["estimated_diagnosis_jobs"] for s in by_subject) + (
        overall_res["estimated_diagnosis_jobs"] if overall_res else 0
    )

    primary_daily = (
        overall_res["daily_details"]
        if overall_res is not None
        else (
            sorted(by_subject, key=lambda x: x["breach_count"], reverse=True)[0]["daily_details"]
            if by_subject
            else []
        )
    )
    label_eval = _compute_label_eval(labeled_anomalies, all_trig_dates)

    return {
        "ok": True,
        "read_only": True,
        "notifications_sent": 0,
        "monitoring_mode": mon_mode,
        "split_dims": split_dims,
        "subject_count": len(by_subject),
        "overall_replay": overall_res,
        "by_subject": by_subject,
        "masked_by_overall_anomalies": masked_by_overall,
        "pending_new_objects": subj_info["pending_new_objects"],
        "object_snapshot_version": subj_info["snapshot_version"],
        "verification_mode": "full_verified" if eff_reconcile else "fast_preview_unverified",
        "reconciliation_executed": eff_reconcile,
        "unverified_warning": (
            None
            if eff_reconcile
            else "当前为快速规则预览模式（未执行数据质量与口径核验），结果仅用于阈值初筛，不得作为正式启用验收依据。"
        ),
        "what_if_override": bool(override_rule or override_baseline or override_target),
        "watch_id": watch.id,
        "watch_name": watch.name,
        "version": ver.version,
        "metric_key": ver.metric_key,
        "scope": dict(eff_scope),
        "start_period": start_period,
        "end_period": end_period,
        "total_checks": total_checks,
        "breach_count": total_breaches,
        "triggered_dates": all_trig_dates,
        "recovery_dates": all_recov_dates,
        "consecutive_anomaly_spans": [
            {**sp, "scope_label": s["scope_label"], "scope": s["scope"]}
            for s in by_subject
            for sp in s["consecutive_anomaly_spans"]
        ],
        "insufficient_data_count": total_insuff,
        "missing_data_count": total_missing,
        "data_quality_blocked_count": total_qblocked,
        "recovery_count": total_recov,
        "estimated_diagnosis_jobs": total_est_diag,
        "label_evaluation": label_eval,
        "daily_details": primary_daily,
    }


def _compute_label_eval(
    labeled_anomalies: Sequence[str] | None,
    triggered_dates: Sequence[str],
) -> dict[str, Any] | None:
    if labeled_anomalies is None:
        return None
    truth = {str(d).strip()[:10] for d in labeled_anomalies if str(d).strip()}
    pred = set(triggered_dates)
    tp = sorted(truth & pred)
    fp = sorted(pred - truth)
    fn = sorted(truth - pred)
    precision = (len(tp) / len(pred)) if pred else (1.0 if not truth else 0.0)
    recall = (len(tp) / len(truth)) if truth else 1.0
    return {
        "labeled_count": len(truth),
        "true_positives": len(tp),
        "false_positives": len(fp),
        "false_negatives": len(fn),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "tp_dates": tp,
        "fp_dates": fp,
        "fn_dates": fn,
    }
