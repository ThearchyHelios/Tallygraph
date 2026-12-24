"""Assess an approved proposition. Occurrence, exposure and business effects are distinct."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from fractions import Fraction

from ..contracts import Json, digest, exact, require
from ..tsm.model import Hypothesis


def _union(events: list[Json]) -> list[Json]:
    by_asset = defaultdict(list)
    for item in events:
        by_asset[item["asset"]].append((datetime.fromisoformat(item["start"]), datetime.fromisoformat(item["end"])))
    out = []
    for asset, periods in sorted(by_asset.items()):
        merged: list[tuple[datetime, datetime]] = []
        for a, b in sorted(periods):
            if not merged or merged[-1][1] < a:
                merged.append((a, b))
            elif b > merged[-1][1]:
                merged[-1] = (merged[-1][0], b)
        for a, b in merged:
            span = b - a
            duration = Fraction((span.days * 86400 + span.seconds) * 1000000 + span.microseconds, 60000000)
            out.append({"asset": asset, "start": a.isoformat(), "end": b.isoformat(), "minutes": exact(duration)})
    return out


def assess(rule: Hypothesis, events: list[Json], *, context: Json) -> Json:
    support, contrary, neutral = [], [], []
    identities = {}
    for item in events:
        key = (item["source"], item["id"])
        signature = digest({k: v for k, v in item.items() if k != "coordinate"})
        require(identities.get(key, signature) == signature, "event_conflict",
                "同一来源的事件身份对应不同内容，需核对版本。")
        if key in identities:
            continue
        identities[key] = signature
        if item["status"] in rule.support:
            support.append(item)
        elif item["status"] in rule.contradict:
            contrary.append(item)
        else:
            neutral.append(item)
    decision = { (True, False): "supported", (False, True): "contradicted",
                 (True, True): "conflict", (False, False): "unresolved"}[bool(support), bool(contrary)]
    intervals = _union(support)
    exposure = sum((Fraction(t["minutes"]) for t in intervals), Fraction())
    origins = {item["origin"] for item in support + contrary}
    return {"method": "evidence.interval_union/1", "rule": digest(rule.wire()), "context": context,
            "proposition": rule.proposition, "alternative": rule.alternative, "limit": rule.evidence_limit,
            "assessment": decision, "support": support, "contradict": contrary, "neutral_count": len(neutral),
            "distinct_origins": len(origins), "intervals": intervals, "minutes": exact(exposure) if support else None,
            "stop": "review_conflict" if decision == "conflict" else "no_discriminating_record"
            if decision == "unresolved" else "approved_checks_complete",
            "claim_limit": "已核对获批来源内的记录。未取得记录不表示事件未发生，暴露时间不能换算成实际损失或责任。"}
