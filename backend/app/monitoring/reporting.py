"""Executive Briefing, Structured Human Review Records & Weekly Report Generator (`reporting.py`).

100% real DB-backed aggregation across `metric_watches`, `metric_watch_versions`, `metric_observations`,
`metric_incidents`, and `metric_incident_events`. Zero hardcoded customer metrics or mock numbers.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import utcnow
from app.db.models_monitoring import (
    MetricIncident,
    MetricIncidentEvent,
    MetricObservation,
    MetricWatch,
)
from app.monitoring.projection import excerpt, project_incident, visible_report
from app.monitoring.watch_access import visible_watch_ids
from app.monitoring.episodes import OPEN_INCIDENT_STATES, serialize_incident

_SEV_RANK = {"critical": 4, "high": 3, "warning": 2, "info": 1}
_QUALITY_ISSUES = ("data_quality_blocked", "missing_data", "delayed_data", "source_unavailable", "permission_revoked")
_HUMAN_REVIEW_ACTIONS = ("ack", "confirm", "reject", "resolve", "reopen", "close")


def _r2(v: float | None) -> float | None:
    return round(float(v), 2) if v is not None else None


def _current_observations(watch_ids: list[str], periods: int, *, through: str | None = None):
    # Bound each series separately. A high-volume watch or per-object series
    # must not push the latest results of other watches out of the briefing.
    obs = MetricObservation
    rank = func.row_number().over(
        partition_by=(obs.watch_id, obs.scope_hash),
        order_by=(obs.period_end.desc(), obs.observed_at.desc(), obs.id.desc()),
    )
    current = (
        select(obs.id, rank.label("position"))
        .join(MetricWatch, MetricWatch.id == obs.watch_id)
        .where(
            obs.watch_id.in_(watch_ids),
            obs.version == func.coalesce(MetricWatch.active_version, MetricWatch.latest_version),
            obs.is_replay.is_(False),
            obs.period_end <= through if through else True,
            obs.is_superseded.is_(False),
        )
        .subquery()
    )
    return (
        select(obs)
        .join(current, current.c.id == obs.id)
        .where(current.c.position <= periods)
        .order_by(obs.period_end.desc(), obs.observed_at.desc(), obs.id.desc())
    )


def _current_incidents(watch_ids: list[str]):
    return (
        select(MetricIncident)
        .join(MetricWatch, MetricWatch.id == MetricIncident.watch_id)
        .where(
            MetricIncident.watch_id.in_(watch_ids),
            MetricIncident.watch_version == func.coalesce(MetricWatch.active_version, MetricWatch.latest_version),
            MetricIncident.state != "retracted",
        )
        .order_by(desc(MetricIncident.last_seen_at))
    )


def _active_incident(inc: MetricIncident) -> bool:
    # Keep the same lifecycle boundary as episodes.find_open_incident.
    # Confirming the cause neither recovers the metric nor closes the episode.
    return inc.state in OPEN_INCIDENT_STATES or (inc.state == "confirmed" and not inc.metric_recovered)


def _priority(obs: MetricObservation) -> tuple[str, int]:
    # A normal sibling must never hide another subject's breach on the same date.
    priority = {"breached": 4, "warning": 3, "recovered": 1, "normal": 1}
    return obs.period_end, priority.get(obs.gate_status, 2)


async def build_monitoring_briefing(
    session: AsyncSession,
    *,
    owner_filter: str | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    """Build Page 1 (经营简报) from real persisted monitoring state."""
    w_stmt = select(MetricWatch).where(MetricWatch.state != "archived").order_by(desc(MetricWatch.updated_at))
    if owner_filter:
        w_stmt = w_stmt.where(MetricWatch.owner == owner_filter)
    if principal is not None:
        w_stmt = w_stmt.where(MetricWatch.id.in_(await visible_watch_ids(session, principal)))
    watches = list((await session.execute(w_stmt)).scalars().all())
    watch_by_id = {w.id: w for w in watches}
    watch_ids = list(watch_by_id.keys())

    if not watch_ids:
        return {
            "generated_at": utcnow().isoformat(),
            "data_updated_at": None,
            "has_demo_data": False,
            "summary_counts": {
                "total_watches": 0,
                "active_watches": 0,
                "shadow_watches": 0,
                "checked_metrics": 0,
                "normal_count": 0,
                "anomaly_count": 0,
                "quality_issue_count": 0,
                "pending_review_count": 0,
                "recovered_count": 0,
            },
            "top_incidents": [],
            "key_trends": [],
            "recovery_progress": [],
            "quality_alerts": [],
            "ai_summary": "当前尚未配置任何指标持续追踪任务。您可在「指标跟踪」页面通过表单或自然语言快速创建监控，或初始化隔离的合成演示环境体验完整闭环。",
        }

    # Fetch recent non-replay, non-superseded observations for all visible watches
    obs_rows = list(await session.scalars(_current_observations(watch_ids, 30)))

    latest_by_watch: dict[str, MetricObservation] = {}
    series: dict[tuple[str, str], list[MetricObservation]] = {}
    data_updated_at: datetime | None = None
    quality_alerts: list[dict[str, Any]] = []

    for o in obs_rows:
        if data_updated_at is None or (o.observed_at and o.observed_at > data_updated_at):
            data_updated_at = o.observed_at
        if o.watch_id not in latest_by_watch or _priority(o) > _priority(latest_by_watch[o.watch_id]):
            latest_by_watch[o.watch_id] = o
        series.setdefault((o.watch_id, o.scope_hash), []).append(o)
        if o.gate_status in _QUALITY_ISSUES and len(quality_alerts) < 12:
            w = watch_by_id.get(o.watch_id)
            quality_alerts.append({
                "observation_id": o.id,
                "watch_id": o.watch_id,
                "watch_name": w.name if w else o.watch_id,
                "metric_key": w.metric_key if w else "",
                "period": o.period_end,
                "gate_status": o.gate_status,
                "quality_status": o.quality_status,
                "trust_level": o.trust_level,
                "reason": o.last_error or "; ".join((o.rule_eval or {}).get("reasons") or []),
            })

    # Fetch incidents for visible watches
    inc_rows = list(await session.scalars(_current_incidents(watch_ids)))

    normal_cnt = 0
    anomaly_cnt = 0
    quality_cnt = 0
    for wid, obs in latest_by_watch.items():
        if obs.gate_status in _QUALITY_ISSUES:
            quality_cnt += 1
        elif obs.gate_status in ("breached", "warning"):
            anomaly_cnt += 1
        elif obs.gate_status in ("normal", "recovered"):
            normal_cnt += 1

    # Also count recent quality-blocked observations if latest day was clean
    quality_issue_total = max(quality_cnt, len({(qa["watch_id"], qa["period"]) for qa in quality_alerts}))

    open_or_pending = [
        i
        for i in inc_rows
        if _active_incident(i) or (i.state == "recovered" and i.resolution_state == "unverified")
    ]
    pending_review_cnt = sum(1 for i in inc_rows if i.resolution_state == "unverified" and i.state != "closed")
    recovered_list = [i for i in inc_rows if i.metric_recovered]

    # Sort top incidents by business impact: open before recovered, severity desc, abs(peak_delta) desc
    def _impact_key(inc: MetricIncident) -> tuple[int, int, float, str]:
        is_open = int(_active_incident(inc))
        sev = _SEV_RANK.get(inc.severity, 1)
        mag = abs(float(inc.peak_delta or inc.latest_delta or 0.0))
        return (is_open, sev, mag, inc.latest_period or "")

    ranked_incidents = sorted(open_or_pending, key=_impact_key, reverse=True)
    top_incidents_out: list[dict[str, Any]] = []
    for inc in ranked_incidents[:10]:
        w = watch_by_id.get(inc.watch_id)
        d = serialize_incident(inc)
        d["watch_name"] = w.name if w else inc.watch_id
        d["watch_state"] = w.state if w else ""
        scope_rows = series.get((inc.watch_id, inc.scope_hash))
        lat_obs = scope_rows[0] if scope_rows else None
        d["latest_metric_value"] = lat_obs.metric_value if lat_obs else None
        d["latest_expected_value"] = lat_obs.expected_value if lat_obs else None
        d["unit"] = lat_obs.unit if lat_obs else ""
        d["trust_level"] = lat_obs.trust_level if lat_obs else "unverified_observational"
        top_incidents_out.append(await project_incident(session, d, principal))

    # Key trends (up to 4 watches, oldest -> newest)
    key_trends: list[dict[str, Any]] = []
    for w in watches[:4]:
        latest_o = latest_by_watch.get(w.id)
        if latest_o is None:
            continue
        pts_raw = list(reversed(series[(w.id, latest_o.scope_hash)]))
        key_trends.append({
            "watch_id": w.id,
            "watch_name": w.name,
            "metric_key": w.metric_key,
            "state": w.state,
            "scope": dict(latest_o.scope_payload or {}),
            "unit": latest_o.unit or "",
            "latest_period": latest_o.period_end,
            "latest_value": _r2(latest_o.metric_value),
            "latest_expected": _r2(latest_o.expected_value),
            "latest_delta": _r2(latest_o.delta_vs_expected),
            "latest_gate_status": latest_o.gate_status,
            "latest_trust_level": latest_o.trust_level,
            "points": [
                {
                    "period": p.period_end,
                    "value": _r2(p.metric_value),
                    "expected": _r2(p.expected_value),
                    "gate_status": p.gate_status,
                }
                for p in pts_raw
            ],
        })

    recovery_progress = [
        {
            "incident_id": inc.id,
            "watch_id": inc.watch_id,
            "watch_name": watch_by_id[inc.watch_id].name if inc.watch_id in watch_by_id else inc.watch_id,
            "metric_key": inc.metric_key,
            "scope_label": inc.scope_label,
            "first_period": inc.first_period,
            "latest_period": inc.latest_period,
            "peak_delta": _r2(inc.peak_delta),
            "recovered_at": inc.recovered_at.isoformat() if inc.recovered_at else None,
            "resolution_state": inc.resolution_state,
            "summary_title": inc.summary_title,
        }
        for inc in recovered_list[:8]
    ]

    # Deterministic grounded executive AI briefing summary (zero fabricated numbers!)
    summary_parts: list[str] = [
        f"当前共管理 {len(watches)} 项指标追踪任务（已检出最新数据 {len(latest_by_watch)} 项，正常 {normal_cnt} 项，异常/预警 {anomaly_cnt} 项，质量阻断/缺失记录 {quality_issue_total} 条）。"
    ]
    if top_incidents_out:
        top0 = top_incidents_out[0]
        fc = top0.get("summary_fact_card") or {}
        summary_parts.append(
            f"当前首要关注事项为「{top0['summary_title']}」（严重级别 {top0['severity']}，峰值偏离 {fc.get('anomaly_magnitude') or top0.get('peak_delta')}，"
            f"主要量化贡献：{fc.get('top_contributor') or '待查看详情'}，复核状态：{top0['resolution_state']}）。"
        )
    if pending_review_cnt > 0:
        summary_parts.append(f"共有 {pending_review_cnt} 条异常事件尚待业务负责人人工复核与现场确认。")
    if recovery_progress:
        summary_parts.append(f"近期已有 {len(recovery_progress)} 条异常事件指标回到恢复区间（其中未完成现场根因闭环的仍保留待复核标记）。")

    has_demo = any(w.name.startswith("[合成演示]") for w in watches)

    return {
        "generated_at": utcnow().isoformat(),
        "data_updated_at": data_updated_at.isoformat() if data_updated_at else None,
        "has_demo_data": has_demo,
        "summary_counts": {
            "total_watches": len(watches),
            "active_watches": sum(1 for w in watches if w.state == "active"),
            "shadow_watches": sum(1 for w in watches if w.state == "shadow"),
            "checked_metrics": len(latest_by_watch),
            "normal_count": normal_cnt,
            "anomaly_count": anomaly_cnt,
            "quality_issue_count": quality_issue_total,
            "pending_review_count": pending_review_cnt,
            "recovered_count": len(recovered_list),
        },
        "top_incidents": top_incidents_out,
        "key_trends": key_trends,
        "recovery_progress": recovery_progress,
        "quality_alerts": quality_alerts,
        "ai_summary": " ".join(summary_parts),
    }


async def list_review_records(
    session: AsyncSession,
    *,
    action: str | None = None,
    metric_key: str | None = None,
    data_issue_only: bool = False,
    owner_filter: str | None = None,
    principal: Any = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List structured human review & feedback records across all incidents."""
    stmt = (
        select(MetricIncidentEvent, MetricIncident, MetricWatch)
        .join(MetricIncident, MetricIncident.id == MetricIncidentEvent.incident_id)
        .join(MetricWatch, MetricWatch.id == MetricIncident.watch_id)
        .where(MetricIncidentEvent.action.in_(_HUMAN_REVIEW_ACTIONS))
        .order_by(desc(MetricIncidentEvent.created_at))
        .limit(max(1, min(limit, 200)))
    )
    if owner_filter:
        stmt = stmt.where(MetricWatch.owner == owner_filter)
    if principal is not None:
        stmt = stmt.where(MetricWatch.id.in_(await visible_watch_ids(session, principal)))
    if action:
        stmt = stmt.where(MetricIncidentEvent.action == action)
    if metric_key:
        stmt = stmt.where(MetricIncident.metric_key == metric_key)

    rows = (await session.execute(stmt)).all()
    items: list[dict[str, Any]] = []
    for ev, inc, watch in rows:
        meta = dict(ev.meta or {})
        is_data_issue = bool(meta.get("data_issue_flag", False))
        if data_issue_only and not is_data_issue:
            continue
        items.append({
            "event_id": ev.id,
            "incident_id": inc.id,
            "incident_title": inc.summary_title,
            "incident_state": inc.state,
            "resolution_state": inc.resolution_state,
            "metric_recovered": bool(inc.metric_recovered),
            "watch_id": watch.id,
            "watch_name": watch.name,
            "metric_key": inc.metric_key,
            "scope_label": inc.scope_label,
            "action": ev.action,
            "from_state": ev.from_state,
            "to_state": ev.to_state,
            "actor": ev.actor,
            "reason": ev.reason,
            "root_cause_note": str(meta.get("root_cause_note") or ""),
            "data_issue_flag": is_data_issue,
            "improvement_action": str(meta.get("improvement_action") or ""),
            "evidence_refs": list(ev.evidence_refs or []),
            "created_at": ev.created_at.isoformat() if ev.created_at else None,
        })
    return {"items": items, "total": len(items)}


async def build_weekly_report(
    session: AsyncSession,
    *,
    days: int = 7,
    window: tuple[date, date] | None = None,
    metric_key: str | None = None,
    owner_filter: str | None = None,
    principal: Any = None,
    restricted: bool = False,
) -> dict[str, Any]:
    """Generate a real data-backed weekly executive analysis report + Markdown export."""
    from app.db.models import Artifact, Run

    now = utcnow()
    eff_days = max(1, min(int(days or 7), 90))
    if window:
        eff_days = (window[1] - window[0]).days + 1
    since_dt = now - timedelta(days=eff_days)
    period_from = (window[0] if window else since_dt.date()).isoformat()
    period_to = (window[1] if window else now.date()).isoformat()

    w_stmt = select(MetricWatch).where(MetricWatch.state != "archived")
    if metric_key:
        w_stmt = w_stmt.where(MetricWatch.metric_key == metric_key)
    if owner_filter:
        w_stmt = w_stmt.where(MetricWatch.owner == owner_filter)
    if principal is not None:
        w_stmt = w_stmt.where(MetricWatch.id.in_(await visible_watch_ids(session, principal)))
    watches = list((await session.execute(w_stmt)).scalars().all())
    watch_by_id = {w.id: w for w in watches}
    watch_ids = list(watch_by_id.keys())

    # Collect authorized standalone diagnosis/check runs (single-shot check sheets) so the weekly report
    # stays 100% consistent with individual check runs even before watches are created!
    standalone_checks: list[dict[str, Any]] = []
    # Key ownership is filtered before taking the 30 visible standalone reports.
    stmt = (select(Artifact.run_id, func.max(Artifact.created_at).label("last_at"))
            .join(Run, Run.id == Artifact.run_id)
            .where(Artifact.kind == "diagnosis_report", Artifact.created_at >= since_dt if not window else True,
                   ~select(MetricObservation.id).where(MetricObservation.diagnosis_run_id == Artifact.run_id).exists())
            .group_by(Artifact.run_id).order_by(desc("last_at"), Artifact.run_id))
    single_checks = []
    offset = 0
    while len(single_checks) < 30:
        page = (await session.execute(stmt.offset(offset).limit(40))).all()
        for rid, created in page:
            rep = await visible_report(session, rid, principal)
            if not rep or (metric_key and rep.get("metric_key") != metric_key):
                continue
            if window and not period_from <= str(rep.get("target_period") or "") <= period_to:
                continue
            single_checks.append((rid, {**rep, "_created_at": created}))
            if len(single_checks) == 30:
                break
        if len(page) < 40:
            break
        offset += len(page)
    if not watch_ids:
        for rid, rep_d in single_checks:
            fc_s = dict(rep_d.get("fact_card") or {})
            cs_s = dict(rep_d.get("check_sheet") or {})
            clues_s = [
                c for c in ((rep_d.get("conclusions") or {}).get("evidenced_associations") or [])
                if isinstance(c, dict) and c.get("kind") == "enriched_event"
            ]
            clue_txts = [
                " · ".join(
                    p
                    for p in (
                        str(c.get("event_type") or ""),
                        f"对象 {c['full_object_label']}" if c.get("full_object_label") else "",
                        f"期次 {c['business_period']}" if c.get("business_period") else "",
                        f"标识 {c['source_record_id'] or c.get('trace_ref')}" if (c.get("source_record_id") or c.get("trace_ref")) else "",
                        f"规则 {c['rule_version']}" if c.get("rule_version") else "",
                    )
                    if p
                )
                for c in clues_s[:3]
            ]
            standalone_checks.append({
                "run_id": rid,
                **excerpt(rep_d),
                "metric_key": str(rep_d.get("metric_key") or ""),
                "metric_name": str(rep_d.get("metric_name") or rep_d.get("metric_key") or ""),
                "scope_label": str(rep_d.get("scope_label") or "全量口径"),
                "base_period": str(rep_d.get("base_period") or ""),
                "target_period": str(rep_d.get("target_period") or ""),
                "base_value": _r2(rep_d.get("base_value")),
                "target_value": _r2(rep_d.get("target_value")),
                "delta": _r2(rep_d.get("delta")),
                "unit": str(rep_d.get("unit") or ""),
                "status": str(rep_d.get("status") or ""),
                "verdict": str(rep_d.get("verdict") or ""),
                "trust_level": str(rep_d.get("trust_level") or "unverified_observational"),
                "check_sheet_status": str(cs_s.get("status") or fc_s.get("check_sheet_status") or ""),
                "observation_only": bool(cs_s.get("observation_only", False)),
                "top_contributor": str(fc_s.get("top_contributor") or "待核查"),
                "concentrated_object": str(fc_s.get("concentrated_object") or "待核查"),
                "event_clues_count": len(clues_s),
                "event_clues_summary": clue_txts,
                "failure_reasons": [str(fr.get("message") or "") for fr in (cs_s.get("failure_reasons") or []) if isinstance(fr, dict)],
                "created_at": rep_d["_created_at"].isoformat() if rep_d.get("_created_at") else None,
                "link": f"/monitoring/checks/{rid}",
            })

        if not standalone_checks:
            empty_md = "# 经营分析周报\n\n当前周期内暂无已配置的指标监控任务或单次检查归因记录。"
        else:
            md_s = [
                f"# AgentLab 经营分析周报（{period_from} ~ {period_to}）",
                f"- **生成时间**：{now.strftime('%Y-%m-%d %H:%M UTC')}",
                f"- **已封存单次检查与归因单**：{len(standalone_checks)} 条（当前尚未配置持续监控任务）",
                "",
                "## 1. 单次检查与归因单汇总",
            ]
            for sc in standalone_checks[:15]:
                obs_tag = " [观测级边界]" if sc["observation_only"] else ""
                ev_s = f"，关联线索（非因果）：{'；'.join(sc['event_clues_summary'])}" if sc["event_clues_summary"] else ""
                md_s.append(
                    f"- **{sc['metric_name']}（{sc['scope_label']}）** {sc['base_period']} → {sc['target_period']}："
                    f"`{sc['base_value']}{sc['unit']}` → `{sc['target_value']}{sc['unit']}`（变化 `{sc['delta']}`，"
                    f"可信态 `{sc['trust_level']}`{obs_tag}，最大贡献：{sc['top_contributor']}{ev_s}，详情：`{sc['link']}`）"
                )
            md_s.append("\n*说明：周报全部指标数据均来自已封存确定性核算记录；未完成人工现场确认的关联线索不等同于确定因果关系。*")
            empty_md = "\n".join(md_s)

        return {
            "generated_at": now.isoformat(),
            "window_days": eff_days,
            "period_from": period_from,
            "period_to": period_to,
            "overall_changes": [],
            "core_anomalies": [],
            "standalone_checks": standalone_checks,
            "top_impact_factors": [],
            "recurring_issues": [],
            "recovered_incidents": [],
            "unresolved_items": [],
            "data_quality_issues": [],
            "improvement_tracking": [],
            "next_period_focus": [],
            "markdown": empty_md,
        }

    # Use the same distinct business periods for the heading, counters and
    # averages. Missing values must not pull an older measurement into either window.
    history = list(await session.scalars(_current_observations(
        watch_ids, 2 * eff_days, through=period_to if window else None,
    )))
    # Weekly history retains genuine recoveries and reviews across version
    # switches. A correction with zero valid breaches is never a recovery.
    inc_rows = list(await session.scalars(
        select(MetricIncident)
        .where(MetricIncident.watch_id.in_(watch_ids), MetricIncident.state != "retracted")
        .where(MetricIncident.latest_period.between(period_from, period_to) if window else True)
        .order_by(desc(MetricIncident.last_seen_at))
        .limit(200)
    ))
    review_rows = (await list_review_records(
        session, metric_key=metric_key, owner_filter=owner_filter, principal=principal, limit=100,
    ))["items"]

    periods = sorted({o.period_end for o in history if o.period_end})
    if not periods:
        # An activated revision may not have observations yet. Older incidents
        # and their recoveries still belong to their original reporting periods.
        periods = sorted({inc.latest_period for inc in inc_rows if inc.latest_period})
    if window:
        prior_from = date.fromordinal(max(1, window[0].toordinal() - eff_days)).isoformat()
        prior_periods = {p for p in periods if prior_from <= p < period_from}
        current_periods = {p for p in periods if period_from <= p <= period_to}
        scope_note = "持续监控按指定统计期汇总，单次检查按目标期列出。复核状态为当前状态。"
    else:
        current_periods = set(periods[-eff_days:])
        prior_periods = set(periods[-2 * eff_days:-eff_days])
        if current_periods:
            period_from, period_to = min(current_periods), max(current_periods)
        scope_note = f"持续监控按最近 {eff_days} 个统计期汇总。单次检查按近 {eff_days} 天的封存时间列出，待闭环事项包含前期遗留。"
    obs_rows = [o for o in history if o.period_end in current_periods]
    prior_values: dict[tuple[str, str], list[float]] = {}
    for o in history:
        if o.period_end in prior_periods and o.metric_value is not None:
            prior_values.setdefault((o.watch_id, o.scope_hash), []).append(float(o.metric_value))

    # 1. Overall changes per watch
    obs_by_watch: dict[str, list[MetricObservation]] = {}
    for o in obs_rows:
        obs_by_watch.setdefault(o.watch_id, []).append(o)

    overall_changes: list[dict[str, Any]] = []
    for w in watches:
        w_obs = list(reversed(obs_by_watch.get(w.id, [])))
        if not w_obs:
            continue
        latest_o = max(w_obs, key=_priority)
        valid_vals = [
            float(o.metric_value) for o in w_obs
            if o.scope_hash == latest_o.scope_hash and o.metric_value is not None
        ]
        recent_slice = valid_vals
        prior_slice = prior_values.get((w.id, latest_o.scope_hash), [])
        avg_recent = (sum(recent_slice) / len(recent_slice)) if recent_slice else None
        avg_prior = (sum(prior_slice) / len(prior_slice)) if prior_slice else None
        overall_changes.append({
            "watch_id": w.id,
            "watch_name": w.name,
            "metric_key": w.metric_key,
            "scope": dict(latest_o.scope_payload or {}),
            "unit": latest_o.unit or "",
            "observations_count": len(w_obs),
            "latest_period": latest_o.period_end,
            "latest_value": _r2(latest_o.metric_value),
            "latest_expected": _r2(latest_o.expected_value),
            "latest_delta": _r2(latest_o.delta_vs_expected),
            "period_avg": _r2(avg_recent),
            "prior_period_avg": _r2(avg_prior),
            "avg_delta": _r2(avg_recent - avg_prior) if (avg_recent is not None and avg_prior is not None) else None,
            "breach_count": sum(1 for o in w_obs if o.breached),
            "quality_blocked_count": sum(
                1 for o in w_obs if o.gate_status in _QUALITY_ISSUES
            ),
        })

    # 2. Core anomalies, impact factors, recurring, recovered & unresolved
    core_anomalies: list[dict[str, Any]] = []
    factor_counter: Counter[str] = Counter()
    watch_inc_counter: Counter[str] = Counter()
    recovered_incidents: list[dict[str, Any]] = []
    unresolved_items: list[dict[str, Any]] = []

    for inc in inc_rows:
        w = watch_by_id.get(inc.watch_id)
        in_window = period_from <= inc.latest_period <= period_to
        outstanding = w and inc.watch_version == (w.active_version or w.latest_version) and (
            _active_incident(inc) or (inc.resolution_state == "unverified" and inc.state != "closed")
        )
        if not in_window and not outstanding:
            continue
        linked_rep = await visible_report(session, inc.latest_diagnosis_run_id, principal)
        fc = dict((linked_rep or {}).get("fact_card") or {})
        linked_cs = dict(linked_rep.get("check_sheet") or {}) if isinstance(linked_rep, dict) else {}
        if in_window:
            watch_inc_counter[inc.watch_id] += 1
        top_c = str(fc.get("top_contributor") or "").strip()
        if in_window and top_c and "无" not in top_c:
            factor_counter[top_c] += 1
        clues = [c for c in (fc.get("related_event_clues") or []) if isinstance(c, dict)]
        clue_summaries: list[str] = []
        for c in clues[:3]:
            c_parts = [
                str(c.get("event_type") or ""),
                f"对象 {c['full_object_label']}" if c.get("full_object_label") else "",
                f"期次 {c['business_period']}" if c.get("business_period") else "",
                f"标识 {c['source_record_id'] or c.get('trace_ref')}" if (c.get("source_record_id") or c.get("trace_ref")) else "",
                f"规则 {c['rule_version']}" if c.get("rule_version") else "",
            ]
            clue_summaries.append(" · ".join(p for p in c_parts if p))
        unverif_ev = [u for u in (fc.get("unverifiable_event_bindings") or []) if isinstance(u, dict)]
        incomp_ev = [c for c in (fc.get("event_completeness_issues") or []) if isinstance(c, dict)]
        entry = {
            "incident_id": inc.id,
            "watch_id": inc.watch_id,
            "watch_name": w.name if w else inc.watch_id,
            "watch_version": inc.watch_version,
            "metric_key": inc.metric_key,
            "scope_label": inc.scope_label,
            "summary_title": inc.summary_title,
            "severity": inc.severity,
            "state": inc.state,
            "resolution_state": inc.resolution_state,
            "metric_recovered": bool(inc.metric_recovered),
            "first_period": inc.first_period,
            "latest_period": inc.latest_period,
            "base_value": _r2(linked_rep.get("base_value")) if isinstance(linked_rep, dict) else None,
            "target_value": _r2(linked_rep.get("target_value")) if isinstance(linked_rep, dict) else None,
            "delta": _r2(linked_rep.get("delta")) if isinstance(linked_rep, dict) else _r2(inc.latest_delta),
            "unit": str(linked_rep.get("unit") or "") if isinstance(linked_rep, dict) else "",
            "trust_level": str(linked_rep.get("trust_level") or fc.get("trust_level") or "") if isinstance(linked_rep, dict) else str(fc.get("trust_level") or ""),
            "check_sheet_status": str(linked_cs.get("status") or ""),
            "observation_only": bool(linked_cs.get("observation_only", False)),
            "peak_delta": _r2(inc.peak_delta),
            "occurrence_count": inc.occurrence_count,
            "latest_diagnosis_run_id": inc.latest_diagnosis_run_id if linked_rep else None,
            **excerpt(linked_rep),
            "top_contributor": top_c or "待核查",
            "concentrated_object": str(fc.get("concentrated_object") or "待核查"),
            "evidence_strength": str(fc.get("evidence_strength") or ""),
            "factor_scope_status": str(fc.get("factor_scope_status") or ""),
            "event_clues_count": len(clues),
            "event_clues_summary": clue_summaries,
            "unverifiable_event_count": len(unverif_ev),
            "incomplete_event_evidence_count": len(incomp_ev),
            "link": f"/monitoring/incidents/{inc.id}",
        }
        if in_window:
            core_anomalies.append(entry)
            if inc.metric_recovered:
                recovered_incidents.append(entry)
        if outstanding:
            unresolved_items.append(entry)

    # Also include authorized standalone single-shot checks not already referenced by an incident!
    incident_run_ids = {str(a.get("latest_diagnosis_run_id") or "") for a in core_anomalies if a.get("latest_diagnosis_run_id")}
    for rid, rep_d in single_checks:
        if rid in incident_run_ids:
            continue
        fc_s = dict(rep_d.get("fact_card") or {})
        cs_s = dict(rep_d.get("check_sheet") or {})
        clues_s = [
            c for c in ((rep_d.get("conclusions") or {}).get("evidenced_associations") or [])
            if isinstance(c, dict) and c.get("kind") == "enriched_event"
        ]
        clue_txts = [
            " · ".join(
                p
                for p in (
                    str(c.get("event_type") or ""),
                    f"对象 {c['full_object_label']}" if c.get("full_object_label") else "",
                    f"期次 {c['business_period']}" if c.get("business_period") else "",
                    f"标识 {c['source_record_id'] or c.get('trace_ref')}" if (c.get("source_record_id") or c.get("trace_ref")) else "",
                    f"规则 {c['rule_version']}" if c.get("rule_version") else "",
                )
                if p
            )
            for c in clues_s[:3]
        ]
        standalone_checks.append({
            "run_id": rid,
            **excerpt(rep_d),
            "metric_key": str(rep_d.get("metric_key") or ""),
            "metric_name": str(rep_d.get("metric_name") or rep_d.get("metric_key") or ""),
            "scope_label": str(rep_d.get("scope_label") or "全量口径"),
            "base_period": str(rep_d.get("base_period") or ""),
            "target_period": str(rep_d.get("target_period") or ""),
            "base_value": _r2(rep_d.get("base_value")),
            "target_value": _r2(rep_d.get("target_value")),
            "delta": _r2(rep_d.get("delta")),
            "unit": str(rep_d.get("unit") or ""),
            "status": str(rep_d.get("status") or ""),
            "verdict": str(rep_d.get("verdict") or ""),
            "trust_level": str(rep_d.get("trust_level") or "unverified_observational"),
            "check_sheet_status": str(cs_s.get("status") or fc_s.get("check_sheet_status") or ""),
            "observation_only": bool(cs_s.get("observation_only", False)),
            "top_contributor": str(fc_s.get("top_contributor") or "待核查"),
            "concentrated_object": str(fc_s.get("concentrated_object") or "待核查"),
            "event_clues_count": len(clues_s),
            "event_clues_summary": clue_txts,
            "failure_reasons": [str(fr.get("message") or "") for fr in (cs_s.get("failure_reasons") or []) if isinstance(fr, dict)],
            "created_at": rep_d["_created_at"].isoformat() if rep_d.get("_created_at") else None,
            "link": f"/monitoring/checks/{rid}",
        })

    top_impact_factors = [{"factor": k, "incident_count": v} for k, v in factor_counter.most_common(6)]
    # Episode occurrence_count spans its entire lifetime. Count only effective
    # breach observations in the requested period for the recurrence summary.
    occurrences = Counter(o.watch_id for o in obs_rows if o.breached)
    recurring_issues = [
        {
            "watch_id": wid,
            "watch_name": watch_by_id[wid].name if wid in watch_by_id else wid,
            "metric_key": watch_by_id[wid].metric_key if wid in watch_by_id else "",
            "incident_count": cnt,
            "total_occurrences": occurrences[wid],
        }
        for wid, cnt in watch_inc_counter.items()
        if cnt >= 2 or occurrences[wid] >= 3
    ]

    # 3. Data quality issues
    data_quality_issues = [
        {
            "observation_id": o.id,
            "watch_id": o.watch_id,
            "watch_name": watch_by_id[o.watch_id].name if o.watch_id in watch_by_id else o.watch_id,
            "metric_key": watch_by_id[o.watch_id].metric_key if o.watch_id in watch_by_id else "",
            "period": o.period_end,
            "gate_status": o.gate_status,
            "trust_level": o.trust_level,
            "reason": o.last_error or "; ".join((o.rule_eval or {}).get("reasons") or []),
        }
        for o in obs_rows
        if o.gate_status in _QUALITY_ISSUES
    ][:20]

    # 4. Improvement tracking from structured human reviews
    tracked_ids = {item["incident_id"] for item in core_anomalies + unresolved_items}
    improvement_tracking = [
        {
            "incident_id": r["incident_id"],
            "watch_name": r["watch_name"],
            "actor": r["actor"],
            "action": r["action"],
            "root_cause_note": r["root_cause_note"],
            "improvement_action": r["improvement_action"],
            "data_issue_flag": r["data_issue_flag"],
            "resolution_state": r["resolution_state"],
            "metric_recovered": r["metric_recovered"],
            "created_at": r["created_at"],
            "link": f"/monitoring/incidents/{r['incident_id']}",
        }
        for r in review_rows
        if r["incident_id"] in tracked_ids and (
            r["improvement_action"] or r["root_cause_note"] or r["data_issue_flag"] or r["action"] in ("confirm", "reject")
        )
    ][:15]

    # 5. Next period focus suggestions
    next_period_focus: list[str] = []
    if unresolved_items:
        next_period_focus.append(
            f"优先闭环 {len(unresolved_items)} 项尚未完成现场确认或仍在持续中的异常（首项：{unresolved_items[0]['summary_title']}）。"
        )
    if recurring_issues:
        next_period_focus.append(
            f"重点复盘反复发生异常的监控项：{', '.join(r['watch_name'] for r in recurring_issues[:3])}。"
        )
    if data_quality_issues:
        next_period_focus.append(
            f"核查并修复 {len(data_quality_issues)} 条数据缺失/不完整周期阻断记录，确保监控基线连续可信。"
        )
    if not next_period_focus:
        latest_by_subject = {(o.watch_id, o.scope_hash): o for o in reversed(obs_rows)}
        if not overall_changes:
            next_period_focus.append("尚无有效的监控观察记录，请先核对数据到达和检查进度。")
        elif any(o.gate_status in ("warning", "breached") for o in latest_by_subject.values()):
            next_period_focus.append("仍有指标处于预警或异常区间，请跟踪后续读数并核实是否恢复。")
        else:
            next_period_focus.append("本周期没有新增的跟进建议，请继续核对后续读数。")

    # Render clean exportable Markdown report
    md_lines: list[str] = [
        f"# AgentLab 经营分析周报（{period_from} ~ {period_to}）",
        f"- **生成时间**：{now.strftime('%Y-%m-%d %H:%M UTC')}",
        f"- {scope_note}",
        f"- **覆盖监控任务**：{len(watches)} 项 ｜ **本周期异常事件**：{len(core_anomalies)} 条 ｜ **已恢复**：{len(recovered_incidents)} 条 ｜ **待闭环/未复核**：{len(unresolved_items)} 条 ｜ **数据质量问题**：{len(data_quality_issues)} 条",
        "",
        "## 1. 本周期整体指标变化",
    ]
    if overall_changes:
        md_lines.append("| 监控任务 | 指标键 | 最新期 | 最新值 | 对比基准 | 偏离 | 异常触发 | 质量阻断 |")
        md_lines.append("|---|---|---|---:|---:|---:|---:|---:|")
        for row in overall_changes:
            md_lines.append(
                f"| {row['watch_name']} | `{row['metric_key']}` | {row['latest_period']} | "
                f"{row['latest_value']}{row['unit']} | {row['latest_expected']}{row['unit']} | "
                f"{row['latest_delta']} | {row['breach_count']} | {row['quality_blocked_count']} |"
            )
    else:
        md_lines.append("- 本周期尚无已落库观察记录。")

    md_lines.append("\n## 2. 核心异常与主要影响因素")
    if core_anomalies:
        for item in core_anomalies[:10]:
            ev_txt = (
                f"，关联线索（非因果）：{'；'.join(item['event_clues_summary'])}"
                if item.get("event_clues_summary")
                else (
                    "，事件取证未读全（已保留已见记录，未输出完整事件结论）"
                    if item.get("incomplete_event_evidence_count")
                    else ("，事件归属无法核实（已按安全边界停止事件取证）" if item.get("unverifiable_event_count") else "")
                )
            )
            md_lines.append(
                f"- **[{item['severity'].upper()}] {item['summary_title']}**（{item['first_period']} ~ {item['latest_period']}，"
                f"峰值偏离 `{item['peak_delta']}`，最大贡献：{item['top_contributor']}，集中对象：{item['concentrated_object']}{ev_txt}，"
                f"状态：`{item['state']}` / 复核：`{item['resolution_state']}`，详情：`{item['link']}`）"
            )
    else:
        md_lines.append("- 本周期无触发业务异常事件。")

    if standalone_checks:
        md_lines.append("\n## 2.5 单次检查与归因单汇总")
        for sc in standalone_checks[:10]:
            obs_tag = " [观测级边界]" if sc["observation_only"] else ""
            ev_s = f"，关联线索（非因果）：{'；'.join(sc['event_clues_summary'])}" if sc["event_clues_summary"] else ""
            md_lines.append(
                f"- **{sc['metric_name']}（{sc['scope_label']}）** {sc['base_period']} → {sc['target_period']}："
                f"`{sc['base_value']}{sc['unit']}` → `{sc['target_value']}{sc['unit']}`（变化 `{sc['delta']}`，"
                f"可信态 `{sc['trust_level']}`{obs_tag}，最大贡献：{sc['top_contributor']}{ev_s}，详情：`{sc['link']}`）"
            )

    md_lines.append("\n## 3. 反复发生的问题")
    if recurring_issues:
        for r in recurring_issues:
            md_lines.append(f"- **{r['watch_name']}**（`{r['metric_key']}`）：累计事件 {r['incident_count']} 次、持续/复发期次 {r['total_occurrences']} 次。")
    else:
        md_lines.append("- 本周期未识别到高频反复异常。")

    md_lines.append("\n## 4. 已恢复异常与尚未解决事项")
    md_lines.append(f"- **已恢复异常**：{len(recovered_incidents)} 项" + (f"（{', '.join(r['summary_title'] for r in recovered_incidents[:5])}）" if recovered_incidents else "。"))
    md_lines.append(f"- **尚未解决/待复核事项**：{len(unresolved_items)} 项" + (f"（{', '.join(u['summary_title'] for u in unresolved_items[:5])}）" if unresolved_items else "。"))

    md_lines.append("\n## 5. 数据质量问题汇总")
    if data_quality_issues:
        for dq in data_quality_issues[:10]:
            md_lines.append(f"- `{dq['period']}` **{dq['watch_name']}** [`{dq['gate_status']}`]：{dq['reason']}")
    elif obs_rows:
        md_lines.append("- 本周期有效观察中没有数据质量阻断记录。")
    else:
        md_lines.append("- 本周期没有可供判断的有效观察记录。")

    md_lines.append("\n## 6. 改善措施与人工复核跟踪")
    if improvement_tracking:
        for imp in improvement_tracking[:10]:
            md_lines.append(
                f"- **{imp['watch_name']}**（{imp['actor']} · `{imp['action']}`）："
                f"现场原因={imp['root_cause_note'] or '未填'}；改善措施={imp['improvement_action'] or '未填'}；"
                f"当前状态=复核 `{imp['resolution_state']}` / 恢复 `{imp['metric_recovered']}`。"
            )
    else:
        md_lines.append("- 本周期暂无登记改善措施的人工复核记录。")

    md_lines.append("\n## 7. 下一周期建议关注事项")
    for foc in next_period_focus:
        md_lines.append(f"- {foc}")

    md_lines.append("\n*说明：周报全部指标数据均来自确定性核算记录；未完成人工现场确认的关联线索不等同于确定因果关系。*")

    return {
        "generated_at": now.isoformat(),
        "window_days": eff_days,
        "period_from": period_from,
        "period_to": period_to,
        "overall_changes": overall_changes,
        "core_anomalies": core_anomalies,
        "standalone_checks": standalone_checks,
        "top_impact_factors": top_impact_factors,
        "recurring_issues": recurring_issues,
        "recovered_incidents": recovered_incidents,
        "unresolved_items": unresolved_items,
        "data_quality_issues": data_quality_issues,
        "improvement_tracking": improvement_tracking,
        "next_period_focus": next_period_focus,
        "markdown": "\n".join(md_lines),
    }
