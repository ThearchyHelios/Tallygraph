"""Read-only calculation changes against one authorized, unchanged watch."""
from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import select

from app.core.artifact_store import canonical_json, content_hash
from app.data.engine import QueryLimits, run_query
from app.data.semantic_metrics import compile_metric_sql
from app.db.models_monitoring import MetricWatchVersion
from app.monitoring.execution import WatchBindingConflict, bind_watch, watch_history_start
from app.monitoring.replay import _replay_single_subject
from app.monitoring.replay_evidence import USABLE
from app.monitoring.subjects import extract_monitoring_target, resolve_monitoring_subjects
from app.semantics.windows import period_days, replay_periods


def _range(trial, grain):
    samples = [trial, *trial.get("samples", [])]
    first = min(date.fromisoformat(t["date_from"]) for t in samples)
    last = max(date.fromisoformat(t["date_to"]) for t in samples)
    periods = replay_periods(first, last, grain)
    if (not periods or len(periods) > 90 or (grain == "week" and first.weekday())
            or period_days(periods[0], grain)[0] != first or period_days(periods[-1], grain)[1] != last):
        raise HTTPException(422, "请按提醒的完整日、周或月选择台账日期。最早到最晚样本之间最多试算 90 期。")
    return first, last, periods


async def _paired(bound, candidate, grain, start, end, dims, tags):
    """One source statement per granularity. Both arms use the same authorized compiler."""
    from app.monitoring.subjects import partition_series

    arms = []
    for number, metric in enumerate((bound.metric, candidate)):
        sql, _ = compile_metric_sql(
            metric, source=bound.source, entities=bound.entities, group_by_date=True, time_grain=grain,
            filters=dict(bound.scope) or None, group_by=list(dims), date_from=start, date_to=end, limit=1000)
        arms.append(f"SELECT {number} AS variant_no, readings.* FROM ({sql}) readings")
    result = await run_query(bound.source, " UNION ALL ".join(arms), limits=QueryLimits(timeout_seconds=20, max_rows=2000))
    if result.truncated or len(result.rows) >= 2000:
        raise HTTPException(422, "试算读数超过上限，请缩小台账期间。")
    sides = []
    for index in (0, 1):
        values = [row[1:] for row in result.rows if row[0] == index]
        if len(values) >= 1000:
            raise HTTPException(422, "试算读数达到查询上限，无法确认完整性，请缩小台账期间。")
        sides.append(partition_series(values, bound.scope, dims, tags))
    return sides


async def simulate(session, link, metric, candidate, trial, principal):
    """Return aggregate changes and an opaque receipt. Never schedule checks or send alerts."""
    ver = await session.scalar(select(MetricWatchVersion).filter_by(
        watch_id=link["id"], version=link["active_edition"]))
    if not ver or ver.metric_key != metric.key or ver.source_id != metric.source_id:
        raise HTTPException(409, "提醒关联已变化，请重新核对。")
    first, last, periods = _range(trial, ver.grain)
    try:
        bound = await bind_watch(session, ver, principal)
        if bound.metric.id != metric.id:
            raise HTTPException(409, "关联指标已变化，请刷新。")
        start = watch_history_start(first, ver.grain, ver.baseline_config or {}).isoformat()
        end = last.isoformat()
        target = extract_monitoring_target(rule_config=ver.rule_config or {})
        info = await resolve_monitoring_subjects(
            session, metric=metric, source=bound.source, base_scope=bound.scope, target_cfg=target,
            entities=bound.entities, date_from=start, date_to=end, principal=principal)
        dims, subjects = info["split_dims"], info["subjects"]
        if not subjects or len(subjects) * len(periods) > 2000:
            raise HTTPException(422, "没有可试算的提醒对象，或对象与周期组合超过 2000 项，请核对范围。")
        readings = {}
        for overall in {s.is_overall for s in subjects}:
            readings[overall] = await _paired(
                bound, candidate, ver.grain, start, end, [] if overall else dims, ver.calendar_tags or {})
    except HTTPException:
        raise
    except (PermissionError, WatchBindingConflict):
        raise HTTPException(409, "提醒版本或来源权限已变化，请在监控中重新核对。") from None
    except Exception:
        # Provider exceptions can contain physical table names and credentials.
        raise HTTPException(422, "暂时无法完整读取两种口径，请检查来源和提醒范围。") from None

    effect = dict(version=ver.version, simulation=True, start=periods[0], end=periods[-1],
                  subjects=len(subjects), comparable=0, excluded=0, added=[], removed=[])
    inputs = []
    for subject in subjects:
        checks = []
        for series in readings[subject.is_overall]:
            points = series.get(subject.scope_hash, [])
            inputs.append((subject.scope_hash, [(p.period, p.value) for p in points]))
            result = await _replay_single_subject(
                session, eval_ver=ver, metric=metric, source=bound.source, subject_scope=subject.scope,
                raw_series=points, eval_periods=periods, all_entities=bound.entities,
                eff_reconcile=False, paired_reports=None)
            checks.append(result["daily_details"])
        for before, after in zip(*checks, strict=True):
            if before["gate_status"] not in USABLE or after["gate_status"] not in USABLE:
                effect["excluded"] += 1
                continue
            effect["comparable"] += 1
            if before["triggered"] != after["triggered"]:
                effect["added" if after["triggered"] else "removed"].append(before["period"])
    return effect, content_hash(canonical_json([ver.id, inputs]))
