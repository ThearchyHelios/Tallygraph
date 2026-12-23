"""Competing predictions, independently checkable counterexamples and untrusted suggestions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.monitoring.claims import normalize_event_enrichment
from app.semantics.windows import calendar_category, history_start, period_days, replay_periods


class Interval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("结束时刻须晚于开始时刻")
        return self


class Material(BaseModel):
    """Supplementary user observations cannot become verified facts."""
    model_config = ConfigDict(extra="forbid")
    kind: Literal["equipment", "transit", "activity"]
    recorded_at: AwareDatetime
    activity: list[Interval] = Field(max_length=64)
    disruptions: list[Interval] = Field(max_length=64)


def _merge(items: list[Interval], window: Interval, cutoff: datetime):
    merged = []
    for entry in sorted(items, key=lambda x: x.start):
        a = max(entry.start, window.start).astimezone(timezone.utc)
        b = min(entry.end, window.end, cutoff).astimezone(timezone.utc)
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def findings(**extra):
    return {"support": [], "opposition": [], "gaps": [], "confirmed": False, **extra}


def countercheck(material: Material | None, cutoff: datetime, window: dict, *, background=False) -> dict:
    out = findings(exploratory=True)
    if background:
        out["opposition"].append("对照中也有同类事件，不能只依据事件出现判断原因。")
    if not material:
        out["gaps"].append("缺少同一对象在异常时段的计划区间与中断记录。")
        return out
    out["origin"] = "unverified_submission"
    if material.recorded_at > cutoff or any(x.end > material.recorded_at for x in material.disruptions):
        out["gaps"].append("补充记录在调查截止时尚不可用，已排除。")
        return out
    if not material.activity or not material.disruptions:
        out["gaps"].append("未提供完整的计划区间与中断区间。")
        return out
    horizon = Interval.model_validate(window)
    planned = _merge(material.activity, horizon, cutoff)
    lost = _merge(material.disruptions, horizon, cutoff)
    if not planned or not lost:
        out["gaps"].append("材料未覆盖目标业务窗口。")
        return out
    seconds = sum(max(0, (min(b, d) - max(a, c)).total_seconds()) for a, b in planned for c, d in lost)
    out["overlap_minutes"] = round(seconds / 60, 4)
    if not seconds:
        out["opposition"].append("补充记录中的中断均在计划活动时段之外，与影响当期活动的预测相悖。")
    else:
        out["support"].append(f"补充材料显示中断与计划重叠 {out['overlap_minutes']:g} 分钟，记录仍待核实。")
        out["gaps"].append("缺少经核准的单位换算和单位时间影响量，无法给出损失上界。")
    return out


PREDICTIONS = {
    "data": ("数据或基准异常", "按原范围复算会偏离已封存的数值。", "独立核验通过且重读结果一致。",
             ("verify_metric",)),
    "structure": ("业务结构变化", "构成项或明细贡献能解释部分变动。", "构成项均未变化，或与主指标反向。",
                  ("verify_factors", "drill_dimension")),
    "event": ("活动中断或现场事件", "异常期有匹配对象的事件，且影响到有效活动时段。",
              "同类事件在可比对象中也常见，或中断发生在计划时段之外。", ("inspect_events", "inspect_counter_examples")),
}


def planner_order(suggestions) -> list[str]:
    """Constrain the planner to known competing predictions. Never accept a scope or an answer."""
    if not isinstance(suggestions, list):
        return []
    order = []
    for item in suggestions[:16]:
        if not isinstance(item, dict) or item.keys() != {"category", "tool"}:
            continue
        category, tool = item["category"], item["tool"]
        if not isinstance(category, str) or category not in PREDICTIONS:
            continue
        if tool in PREDICTIONS[category][3] and tool not in order:
            order.append(tool)
    # The independent reading stays mandatory. The remaining valid choices
    # have an order, even when two plans select exactly the same set of tools.
    return sorted(order, key=lambda tool: tool != "verify_metric")


def hypotheses(scope, outputs):
    rows = []
    for category, (label, prediction, falsifier, tools) in PREDICTIONS.items():
        row = findings(category=category, label=label, scope=scope, prediction=prediction,
                       falsifier=falsifier, tools=list(tools))
        for tool in tools:
            if tool not in outputs:
                row["gaps"].append("尚未完成" + tool + "。")
                continue
            for key in ("support", "opposition", "gaps"):
                row[key].extend(outputs[tool].get(key, []))
        row["status"] = ("mixed" if row["opposition"] and row["support"] else
                         "opposed" if row["opposition"] else "supported" if row["support"] else "unknown")
        rows.append(row)
    return rows


def comparison_design(ctx, report=None, facts=None):
    grain = ctx["time_grain"]
    window = None
    if grain in ("day", "week", "month"):
        zone = ZoneInfo(ctx["timezone"] or "UTC")
        rule = ((report or {}).get("verification_context") or {}).get("calendar_rule") or {}
        first, last = period_days(ctx["target_period"], grain)
        cutoff = datetime.min.time().replace(hour=int(rule.get("business_day_cutoff_hour") or 0))
        start = datetime.combine(first, cutoff, tzinfo=zone)
        end = datetime.combine(last + timedelta(days=1), cutoff, tzinfo=zone)
        window = {"start": start.isoformat(), "end": end.isoformat()}
    observed = [
        {"ref": ref, "rule_version": row["rule_version"], "period": row["period"],
         "lag_periods": row["window"].get("lag_periods")}
        for ref, row in (facts or {}).items() if row["kind"] == "event" and isinstance(row.get("window"), dict)
    ]
    return {
        "anomaly_window": window, "event_windows": observed,
        "scope": ctx["scope"], "grain": ctx["time_grain"], "as_of_utc": ctx["as_of_utc"],
        "matching": ["same_object", "same_weekday" if grain == "day" else "same_grain"],
        **({"history_days": 28} if grain == "day" else {"history_periods": 4}),
        "minimum_sample": 2,
        "exclusions": ["baseline", "target", "future", "missing", "calendar_exception"],
        "base": ctx["base_period"], "target": ctx["target_period"], "exploratory": True,
    }


def counter_evidence(report, facts, ctx, material=None):
    cutoff = datetime.fromisoformat(ctx["as_of_utc"])
    coverage = facts.get("coverage", {}).get("value")
    linked = {f["subject"] for f in facts.values() if f["kind"] == "event"}
    events = [r for r in report["conclusions"]["evidenced_associations"]
              if r.get("kind") == "enriched_event" and r.get("event_type") in linked]
    background = False
    samples = []
    for row in events:
        observed = normalize_event_enrichment(row)
        sample = {"event_type": row["event_type"], "control_n": row.get("ctrl_cohort_size"),
                  "control_hits": row.get("ctrl_hit_entities"), "status": observed["lift_status"]}
        if sample["status"] == "valid" and observed["lift"] is not None:
            sample["lift"] = observed["lift"]
            background |= observed["lift"] <= 1
        samples.append(sample)
    if ctx.get("time_grain") not in ("day", "week", "month"):
        return findings(gaps=["当前粒度缺少经确认的时段对照设计。"], controls=samples)
    window = comparison_design(ctx, report, facts)["anomaly_window"]
    out = countercheck(material, cutoff, window, background=background)
    out.update(controls=samples, coverage=coverage)
    if not samples or any(s["status"] != "valid" for s in samples):
        out["gaps"].append("可比对象不足或对照未命中，不报告富集倍数。")
    return out


def sealed_findings(tool, facts, *, dimensions=()):
    out = findings(refs=[])
    if tool == "inspect_events":
        out["coverage"] = facts.get("coverage", {}).get("value", "events_unknown")
        for fid, row in facts.items():
            if row["kind"] == "event":
                out["refs"].append(fid)
                out["support"].append(f"{row['period']} 有同对象的 {row['subject']} 记录，需核实实际影响。")
        if out["coverage"] == "events_no_hits" and not out["refs"]:
            out["opposition"].append("已核查的对象和时间窗内未发现关联记录。")
        elif out["coverage"] != "events_observed" or not out["refs"]:
            out["gaps"].append({
                "events_restricted": "部分关联记录无权读取，无法排除事件影响。",
                "events_not_run": "未执行关联记录查询。",
                "events_incomplete": "关联记录查询被截断或依据不完整，需补查。",
            }.get(out["coverage"], "关联记录的核查范围无法确认。"))
        return out

    allowed = ("factor",) if tool == "verify_factors" else ("slice", "others", "unallocated_deduction")
    result = []
    for fid, row in facts.items():
        axis = (row.get("object_path") or {}).get("axis")
        if row["kind"] not in allowed or (dimensions and axis not in dimensions):
            continue
        out["refs"].append(fid)
        label = row.get("display_name") or row["subject"]
        component = {k: row.get(k) for k in ("subject", "value", "unit", "complete", "offset", "kind")}
        result.append({**component, "axis": axis, "display_name": label})
        if row.get("offset"):
            out["opposition"].append(f"{label} 的贡献方向相反。")
        elif Decimal(row["value"]) != 0:
            out["support"].append(f"{label} 存在同向贡献，仅说明构成变化。")
    out["components"] = result[:20]
    out["ranking_allowed"] = bool(result) and len(result) <= 20 and all(r["complete"] for r in result)
    if not result:
        out["gaps"].append("没有获准且通过闭合核验的分解结果。")
    elif not out["ranking_allowed"]:
        out["gaps"].append("证据未覆盖所有明细或有未分配项，无法给出全局排名。")
    return out


async def reread(report, ctx, *, controls=False):
    """Inspect the original scope only. Do not leave an app DB transaction open over the read."""
    from app.api.deps import current_principal
    from app.data.engine import QueryLimits, run_query
    from app.data.entities import list_entities
    from app.data.semantic_metrics import compile_metric_sql, get_metric
    from app.db import base
    from app.db.models import DataSource
    from app.monitoring.source_identity import is_dispatch_source

    start, target = ctx["base_period"], ctx["target_period"]
    design = comparison_design(ctx, report)
    grain = ctx["time_grain"]
    if controls:
        first, _ = period_days(target, grain)
        if grain == "day":
            selected = {(first - timedelta(days=i)).isoformat() for i in range(7, design["history_days"] + 1, 7)}
        else:
            oldest = history_start(first, grain, 0, design["history_periods"])
            selected = set(replay_periods(oldest, first - timedelta(days=1), grain))
        tags = (report.get("verification_context") or {}).get("calendar_tags") or {}
        selected = {key for key in selected if key not in (start, target)
                    and calendar_category(tags.get(key)) == calendar_category(tags.get(target))}
        if not selected:
            return findings(gaps=["可比历史期均不适用。"], sample_size=0)
        start, target = min(selected), max(selected)
    first_day, _ = period_days(start, grain)
    _, last_day = period_days(target, grain)
    async with base.SessionLocal() as db:
        metric = await get_metric(db, ctx["metric_key"])
        source = await db.get(DataSource, metric.source_id)
        if (not is_dispatch_source(source, ctx, current_principal()) or metric.status != "enabled"
                or metric.version != ctx["metric_version"]):
            raise ValueError("stale_input")
        sql, _ = compile_metric_sql(metric, source=source, entities=await list_entities(db),
            date_from=first_day.isoformat(), date_to=last_day.isoformat(), group_by_date=True, time_grain=grain,
            filters=ctx["scope"] or None, limit=501)
        db.expunge(source)
    result = await run_query(source, sql, limits=QueryLimits(timeout_seconds=15, max_rows=501))
    if len(result.rows) > 500 or getattr(result, "truncated", False):
        return findings(gaps=["来源结果被截断，无法进行完整核对。"], stop="source_blocked")
    rows = {str(row[0]): Decimal(str(row[-1])) for row in result.rows if row and row[-1] is not None}
    if controls:
        matches = sorted(selected.intersection(rows))
        sample = [rows[d] for d in matches]
        out = findings(sample_size=len(sample), design=design, matched_periods=matches)
        if len(sample) < design["minimum_sample"]:
            out["gaps"].append("同一对象的可比统计期不足，不推断变化是否异常。")
        else:
            out["reference_range"] = [str(min(sample)), str(max(sample))]
            if min(sample) <= Decimal(str(report["target_value"])) <= max(sample):
                out["opposition"].append("目标值落在可比历史期范围内，仍需排除日常波动。")
        return out
    if start not in rows or target not in rows or start >= target:
        return findings(gaps=["没有完整的两期数据。"], stop="source_blocked")
    actual = [rows[start], rows[target]]
    expected = [Decimal(str(report[k])) for k in ("base_value", "target_value")]
    if any(abs(x-y) > Decimal("0.0001") for x, y in zip(actual, expected)):
        return findings(support=["当前来源与原报告不一致，请重新发起检查。"], stop="input_changed")
    return findings(opposition=["同范围两期重读与已封存数值一致。"], refs=["base", "target"],
                    checked_values=list(map(str, actual)),
                    gaps=[] if ctx.get("data_revision") else ["来源没有固定快照版本，重读仅证明本次两期数值一致。"])
