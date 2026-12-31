"""Rank approved follow-up checks using certified rows. No query, cause or probability is inferred."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction

from ..contracts import Json, digest, exact, number
from ..tsm.model import Hypothesis, ModelRevision


def members(endpoint: Json, request: Json, axis: str) -> dict[str, str]:
    if axis in endpoint["groups"]:
        index = endpoint["groups"].index(axis)
        return {r["members"][index]: r["labels"][index] for r in endpoint["cells"]
                if r["members"][index] != "__unknown__"}
    return {f["members"][0]: f["members"][0] for f in request["filters"]
            if f["dimension"] == axis and f["op"] == "in" and len(f["members"]) == 1
            and f["members"][0] != "__unknown__"}


def _signals(rule: Hypothesis, views: Json) -> tuple[str, Json, dict[str, Fraction]]:
    view = views.get("C06") or views.get("C05") or {}
    signals: dict[str, Fraction] = defaultdict(Fraction)
    if rule.subject not in view.get("groups", []) or rule.signal == "manual":
        return "", {}, {}
    if rule.signal in ("share", "within") and not view.get("components"):
        return "", {}, {}
    axis = view["groups"].index(rule.subject)
    for row in view["rows"]:
        member = row["members"][axis]
        if rule.signal == "share":
            signals[member] += 100 * (number(row["weights"][1]) - number(row["weights"][0]))
        else:
            signals[member] += number(row["rate" if rule.signal == "within" else "net"])
    return ("C06" if view.get("components") else "C05"), view, signals


def propose(model: ModelRevision, point: Json, request: Json, views: Json, costs: dict[str, int]) -> Json:
    candidates, skipped = [], []
    for key, rule in model.hypotheses.items():
        if key not in costs:
            continue
        eligible = members(point, request, rule.subject)
        op, view, signals = _signals(rule, views)
        if not eligible:
            skipped.append({"hypothesis": key, "reason": "原观测未确定该角色的成员。"})
            continue
        if not signals:
            skipped.append({"hypothesis": key, "reason": "由用户提供线索后再查。" if rule.signal == "manual"
                            else "当前没有所需视角，可单独选择对象核查。"})
            continue
        found = False
        for subject, label in eligible.items():
            value = signals.get(subject, Fraction())
            if not value or rule.direction == "decrease" and value > 0 or rule.direction == "increase" and value < 0:
                continue
            found = True
            candidates.append({"hypothesis": key, "subject": subject, "label": label,
                               "category": rule.category, "axis": rule.subject, "signal": rule.signal,
                               "unit": "个百分点" if rule.signal == "share" else view["unit"], "value": exact(value),
                               "queries": costs[key], "operation": op, "view": view["id"],
                               "comparison": view["comparison_id"], "rule": digest(rule.wire())})
        if not found:
            skipped.append({"hypothesis": key, "reason": "当前信号未达到批准的方向，可根据其他线索单独核查。"})
    # Do not compare unlike magnitudes. Data and definition checks precede
    # business explanations, then compare like signals and explicit read costs.
    priority = {"data": 0, "definition": 1, "operations": 2, "environment": 3}
    candidates.sort(key=lambda x: (priority[x["category"]], x["signal"], x["unit"],
                                   -abs(number(x["value"])), x["queries"], x["hypothesis"], x["subject"]))
    return {"candidates": candidates[:20], "total": len(candidates), "skipped": skipped,
            "order": "quality_then_like_signal_then_cost/1", "requires_consent": True}
