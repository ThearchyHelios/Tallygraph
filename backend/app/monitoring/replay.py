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
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cluster.workloads import admit
from app.data.engine import QueryLimits, run_query
from app.data.semantic_metrics import compile_metric_sql
from app.db.models import DataSource
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.monitoring.execution import bind_watch, watch_history_start
from app.monitoring.evaluator import evaluate_watch_period
from app.semantics.windows import period_days, replay_periods
from app.monitoring.replay_evidence import USABLE, comparison_basis, differences, outcome
from app.monitoring.policy import SeriesPoint
from app.monitoring.subjects import (
    SubjectSpec,
    extract_monitoring_target,
    fetch_grouped_metric_series,
    resolve_monitoring_subjects,
)


async def fetch_metric_series(
    *,
    metric: Any,
    source: DataSource,
    scope: Mapping[str, Any],
    grain: str,
    date_from: str,
    date_to: str,
    entities: Sequence[Any],
    calendar_tags: Mapping[str, str] | None = None,
) -> tuple[Any, DataSource, list[SeriesPoint]]:
    """Query historical time series for a SemanticMetric within `[date_from, date_to]`."""
    sql, _ = compile_metric_sql(
        metric,
        source=source,
        entities=entities,
        date_from=date_from,
        date_to=date_to,
        group_by_date=True,
        time_grain=grain,
        filters=dict(scope) or None,
        limit=1000,
    )
    res = await run_query(source, sql, limits=QueryLimits(timeout_seconds=20, max_rows=500))
    if res.truncated:
        raise ValueError("历史数据超过查询上限，请分段回放。")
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
    paired_reports: dict | None,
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
            paired_reports=paired_reports,
            as_of_local_date=period_days(period, eval_ver.grain)[1] + timedelta(days=1),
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
        row_dict["reconciled"] = p_eval.reconciliation is not None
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


@admit("replay")
async def run_watch_replay(
    session: AsyncSession,
    *,
    watch_id: str,
    version: int | None = None,
    compare_version: int | None = None,
    expected_active_version: int | None = None,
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

    bound = await bind_watch(session, ver, principal)
    metric, source, all_entities, eff_scope = bound.metric, bound.source, bound.entities, bound.scope
    eff_reconcile = bool(run_reconciliation and not fast_preview)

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

    versions = [eval_ver]
    if expected_active_version is not None and watch.active_version != expected_active_version:
        raise ValueError("生效版本已经变化，请刷新后再对比。")
    if compare_version is not None:
        other = await session.scalar(select(MetricWatchVersion).where(
            MetricWatchVersion.watch_id == watch_id, MetricWatchVersion.version == compare_version))
        if other is None:
            raise ValueError("未找到需要比较的监控版本。")
        await bind_watch(session, other, principal)
        if comparison_basis(eval_ver) != comparison_basis(other):
            raise ValueError("两套规则的口径、统计范围、日历、核验方式或跟踪对象不同，请分别回放。")
        versions.append(other)
    grain = eval_ver.grain or "day"
    s_date, _ = period_days(start_period, grain)
    _, e_date = period_days(end_period, grain)
    if e_date < s_date:
        raise ValueError("回放结束日期不能早于开始日期")

    warmup_from = min(watch_history_start(s_date, grain, v.baseline_config or {}) for v in versions).isoformat()
    eval_periods = replay_periods(s_date, e_date, grain)

    if len(eval_periods) > 500:
        raise ValueError("回放超过 500 个周期，请缩短时间范围。")
    subj_info = dict(subjects=[SubjectSpec(eff_scope, ver.scope_hash, bound.scope_label or "整体", is_overall=True)],
                     split_dims=[], pending_new_objects=[], snapshot_version=target_cfg["object_snapshot_version"])
    if mon_mode != "overall":
        subj_info = await resolve_monitoring_subjects(
            session, metric=metric, source=source, base_scope=eff_scope, target_cfg=target_cfg,
            entities=all_entities, date_from=warmup_from, date_to=e_date.isoformat(), principal=principal)
    query = dict(metric=metric, source=source, grain=grain, date_from=warmup_from, date_to=e_date.isoformat(),
                 entities=all_entities, calendar_tags=eval_ver.calendar_tags or {})
    split_dims = subj_info["split_dims"]
    grouped = await fetch_grouped_metric_series(
        base_scope=eff_scope, split_dims=split_dims, **query) if split_dims else {}
    overall = []
    if mon_mode in ("overall", "both") or not split_dims:
        _, _, overall = await fetch_metric_series(scope=eff_scope, **query)

    evaluations = [[] for _ in versions]
    for subject in subj_info["subjects"]:
        points = overall if subject.is_overall else grouped.get(subject.scope_hash, [])
        paired = {} if compare_version is not None else None
        for version_row, results in zip(versions, evaluations, strict=True):
            details = await _replay_single_subject(
                session, eval_ver=version_row, metric=metric, source=source, subject_scope=subject.scope,
                raw_series=points, eval_periods=eval_periods, all_entities=all_entities,
                eff_reconcile=eff_reconcile, paired_reports=paired)
            results.append(dict(scope=dict(subject.scope), scope_hash=subject.scope_hash,
                                scope_label=subject.scope_label, is_overall=subject.is_overall,
                                is_new_object=subject.is_new_object, **details))

    summaries = [
        _summary(watch, row, results, subj_info, eval_periods, eff_reconcile, row is not ver and row is eval_ver,
                 start_period, end_period, eff_scope, labeled_anomalies, mon_mode)
        for row, results in zip(versions, evaluations, strict=True)
    ]
    primary = summaries[0]
    if len(summaries) == 2:
        primary["companion"] = summaries[1]
        # Simulations change the first rule. For a version comparison the first rule
        # is the live reference and the second the proposed version.
        before, after = evaluations[::-1] if primary["what_if_override"] else evaluations
        primary["changes"] = differences(before, after)
    return primary


def _summary(watch, ver, results, subj_info, periods, eff_reconcile, simulated,
             start_period, end_period, eff_scope, labeled_anomalies, mon_mode):
    evidence = outcome(results, periods=periods, full=eff_reconcile, simulated=simulated)
    overall_res = next((entry for entry in results if entry["is_overall"]), None)
    by_subject = [entry for entry in results if not entry["is_overall"]]
    split_dims = subj_info["split_dims"]

    # Identify anomalies masked by overall aggregate!
    masked_by_overall: list[dict[str, Any]] = []
    if overall_res is not None:
        overall_by_p = {str(d["period"]): d for d in overall_res["daily_details"]}
        for s_entry in by_subject:
            for d in s_entry["daily_details"]:
                if d.get("triggered"):
                    ov = overall_by_p.get(str(d["period"])) or {}
                    if ov.get("gate_status") in USABLE and not ov.get("triggered"):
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
    evaluated = [*by_subject, *([overall_res] if overall_res else [])]
    all_trig_dates = sorted({dt for s in evaluated for dt in s["triggered_dates"]})
    all_recov_dates = sorted({dt for s in evaluated for dt in s["recovery_dates"]})
    total_checks = sum(s["total_checks"] for s in evaluated)
    total_breaches = sum(s["breach_count"] for s in evaluated)
    total_insuff = sum(s["insufficient_data_count"] for s in evaluated)
    total_missing = sum(s["missing_data_count"] for s in evaluated)
    total_qblocked = sum(s["data_quality_blocked_count"] for s in evaluated)
    total_recov = sum(s["recovery_count"] for s in evaluated)
    total_est_diag = sum(s["estimated_diagnosis_jobs"] for s in evaluated)

    primary_daily = (
        overall_res["daily_details"]
        if overall_res is not None
        else (
            sorted(by_subject, key=lambda x: x["breach_count"], reverse=True)[0]["daily_details"]
            if by_subject
            else []
        )
    )
    label_eval = _compute_label_eval(labeled_anomalies, all_trig_dates, evaluated)

    return {
        "ok": True,
        "read_only": True,
        "notifications_sent": 0,
        "monitoring_mode": mon_mode,
        "split_dims": split_dims,
        "subject_count": 1 if mon_mode == "overall" else len(by_subject),
        "evidence": evidence,
        "overall_replay": overall_res if mon_mode == "both" else None,
        "by_subject": by_subject,
        "masked_by_overall_anomalies": masked_by_overall,
        "pending_new_objects": subj_info["pending_new_objects"],
        "object_snapshot_version": subj_info["snapshot_version"],
        "verification_mode": "full_verified" if eff_reconcile else "fast_preview_unverified",
        "reconciliation_executed": evidence["reconciliations"] > 0,
        "unverified_warning": (
            None
            if eff_reconcile
            else "当前为快速规则预览模式（未执行数据质量与口径核验），结果仅用于阈值初筛，不得作为正式启用验收依据。"
        ),
        "what_if_override": simulated,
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
            for s in evaluated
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
    subjects: Sequence[dict],
) -> dict[str, Any] | None:
    if not labeled_anomalies:
        return None
    labels = {str(d).strip() for d in labeled_anomalies if str(d).strip()}
    # Date-level labels mean at least one subject triggered. A positive reading
    # proves this even when another subject is missing. A negative needs all.
    pred = set(triggered_dates)
    complete = [{r["period"] for r in s["daily_details"] if r["gate_status"] in USABLE}
                for s in subjects]
    eligible = pred | (set.intersection(*complete) if complete else set())
    truth = labels & eligible
    if not truth:
        return None
    tp = sorted(truth & pred)
    fp = sorted(pred - truth)
    fn = sorted(truth - pred)
    precision = (len(tp) / len(pred)) if pred else (1.0 if not truth else 0.0)
    recall = (len(tp) / len(truth)) if truth else 1.0
    return {
        "labeled_count": len(truth),
        "excluded_labels": sorted(labels - truth),
        "true_positives": len(tp),
        "false_positives": len(fp),
        "false_negatives": len(fn),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "tp_dates": tp,
        "fp_dates": fp,
        "fn_dates": fn,
    }
