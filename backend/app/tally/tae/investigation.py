"""Assess one proposition. Evidence direction, coverage and elapsed exposure are separate."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from fractions import Fraction
from typing import Iterable

from ..contracts import Json, digest, exact, number, require
from ..tsm.model import Hypothesis

Span = tuple[datetime, datetime]


def _union(events: Iterable[Json]) -> dict[str, list[Span]]:
    by_asset = defaultdict(list)
    for item in events:
        by_asset[item["asset"]].append((datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"])))
    result = {}
    for asset, periods in sorted(by_asset.items()):
        merged: list[Span] = []
        for a, b in sorted(periods):
            if not merged or merged[-1][1] < a:
                merged.append((a, b))
            elif b > merged[-1][1]:
                merged[-1] = (merged[-1][0], b)
        result[asset] = merged
    return result


def _intersect(left: dict[str, list[Span]], right: dict[str, list[Span]]) -> dict[str, list[Span]]:
    out = defaultdict(list)
    for asset in sorted(left.keys() & right.keys()):
        x, y = left[asset], right[asset]
        i = j = 0
        while i < len(x) and j < len(y):
            start, end = max(x[i][0], y[j][0]), min(x[i][1], y[j][1])
            if start < end:
                out[asset].append((start, end))
            if x[i][1] <= y[j][1]:
                i += 1
            else:
                j += 1
    return dict(out)


def _intervals(merged: dict[str, list[Span]]) -> list[Json]:
    out = []
    for asset, periods in sorted(merged.items()):
        for a, b in periods:
            span = b - a
            duration = Fraction((span.days * 86400 + span.seconds) * 1000000 + span.microseconds, 60000000)
            out.append({"asset": asset, "start": a.isoformat(), "end": b.isoformat(), "minutes": exact(duration)})
    return out


def _minutes(rows: list[Json]) -> str | None:
    return exact(sum((number(t["minutes"]) for t in rows), Fraction())) if rows else None


def assess(rule: Hypothesis, events: list[Json], *, context: Json) -> Json:
    support, contrary, neutral, windows, responses = [], [], [], [], []
    identities = {}
    for item in events:
        key = (item["stream"], item["id"])
        signature = digest({k: v for k, v in item.items() if k != "coordinate"})
        require(identities.get(key, signature) == signature, "event_conflict",
                "同一来源的事件身份对应不同内容或用途，需核对版本。")
        if key in identities:
            continue
        identities[key] = signature
        if item["role"] == "window":
            windows.append(item)
        elif item["role"] == "response":
            responses.append(item)
        elif item["status"] in rule.support:
            support.append(item)
        elif item["status"] in rule.contradict:
            contrary.append(item)
        else:
            neutral.append(item)
    coverage = context["coverage"]
    bounded = any(c["role"] == "window" for c in coverage)
    closed = all(c["window_covered"] and c["reporting_closed"] for c in coverage)
    matched = defaultdict(set)
    for item in support:
        matched[item["asset"]].add(item["status"])
    required = sorted(set(rule.support) - {item["status"] for item in support}) if rule.require_all_support else []
    aligned = not rule.require_all_support or any(set(rule.support) <= states for states in matched.values())
    decision = {(True, False): "supported", (False, True): "contradicted",
                (True, True): "conflict", (False, False): "unresolved"}[bool(support), bool(contrary)]
    if not aligned and decision == "supported":
        decision = "unresolved"
    # First merge each asset's intervals, then intersect with its own approved
    # windows. A response is evidence about mitigation, not a denial of the event.
    positive = _union(support) if rule.mode == "interval" else {}
    effective = _intersect(positive, _union(windows)) if bounded else positive
    intervals = _intervals(effective)
    overlap = _intervals(_intersect(effective, _union(responses)))
    outside = _intervals(positive)
    origins = {item["origin"] for item in support + contrary}
    gaps = []
    if not closed:
        gaps.append("尚未证明全部来源覆盖该窗口且已过迟报期，缺少记录不能充当反证。")
    if required:
        gaps.append("仍缺必要支持状态 " + "、".join(required) + "。")
    elif not aligned:
        gaps.append("不同支持状态未能对应到同一个对象。")
    if bounded and positive and _minutes(outside) != _minutes(intervals):
        gaps.append("有记录未能与同一对象的有效作业窗口匹配，仅核算已对齐的重合部分。")
    if len(origins) < len(support) + len(contrary) or context.get("shared_source"):
        gaps.append("存在同源记录或使用了原观测来源，不能当作多方独立确认。")
    if overlap:
        gaps.append("存在同期替代措施记录，尚不能据此确定实际完成量。")
    if decision == "conflict":
        stop = "review_conflict"
    elif not aligned or bounded and support and not intervals:
        stop = "missing_prerequisite"
    elif decision == "unresolved":
        stop = "no_discriminating_record" if closed else "awaiting_coverage"
    else:
        stop = "approved_checks_complete"
    return {"method": "evidence.interval_union/1", "rule": digest(rule.wire()), "context": context,
            "proposition": rule.proposition, "alternative": rule.alternative, "limit": rule.evidence_limit,
            "assessment": decision, "support": support, "contradict": contrary, "neutral_count": len(neutral),
            "distinct_origins": len(origins), "intervals": intervals, "minutes": _minutes(intervals),
            "window_basis": "approved_intersection" if bounded else "selected_time",
            "windows": windows, "responses": responses, "response_overlap": overlap,
            "response_minutes": _minutes(overlap), "coverage_confirmed": closed, "gaps": gaps,
            "unmet_support": required, "stop": stop,
            "claim_limit": "只核对所选对象和获批记录。暴露时间不能换算成实际损失、责任或变化的因果份额。"}
