"""Exact, monotone integer goal seeking on the one supported monitoring decision model."""
from decimal import Decimal, ROUND_CEILING

from agentlab_harness.decision.model import OptionDef, Parameter, Worksheet

from app.monitoring.quality import _round_dec, reconcile_ratio_values
from app.monitoring.scenario_basis import MODEL


def required_increment(n: int, d: int, target: Decimal, step: int) -> int:
    # d and step are positive, so this is a monotone integer grid. Unlike the
    # continuous what-if solver no floating tolerance is permitted at the goal.
    steps = ((target * d - 100 * n) / (100 * step)).to_integral_value(rounding=ROUND_CEILING)
    return max(0, int(steps) * step)


def _resources(rows, option, amount):
    """Plans are alternatives. Shared physical allocations within one plan count only once."""
    used, groups, issues = {}, set(), []
    duplicates = 0
    for item in rows:
        if item["option"] != option:
            continue
        key, group = item["id"], item.get("exclusive_group")
        if key in used:
            duplicates += 1
            if used[key] != item:
                issues.append("同一资源的数量或互斥组冲突。")
            continue
        if group and group in groups:
            issues.append("同一互斥组内只能使用一项资源。")
        groups.add(group)
        used[key] = item
    if used and sum(it["quantity"] for it in used.values()) != amount:
        issues.append("资源去重后的总数量与方案增量不符。")
    return duplicates, issues


def compare(card: dict, control: dict, request: dict, worksheet_id: str) -> dict:
    n, d = card["numerator"], card["denominator"]
    step, maximum = control["step"], control["maximum"]
    low, high = request["low"], request["high"]
    if not (0 <= n < d and 0 < step <= maximum <= d - n and maximum % step == 0 and 0 < low < high):
        raise ValueError("需有可用增量，且保守方案的数量应小于积极方案。")
    target = Decimal(request["target"])
    if not Decimal(0) <= target <= 100:
        raise ValueError("目标百分数应在 0 至 100 之间。")

    def value(x):
        return reconcile_ratio_values(n + x, d).value

    def meets(x):
        return (n + x) * 100 >= target * d

    needed = required_increment(n, d, target, step)
    if (needed < 0 or needed % step or not meets(needed)
            or (needed and meets(needed - step)) or _round_dec(value(0)) != card["display"]):
        raise ValueError("零干预或目标反推回代失败，请重新核对来源和步长。")
    costs = request.get("costs") or {}
    priced = all(costs.get(key) for key in ("unit_price", "currency", "period", "basis", "source"))
    rows, options = [], []
    for key, title, amount in (("baseline", "不行动", 0), ("low", "保守", low), ("high", "积极", high)):
        duplicates, violations = _resources(request.get("resources", []), key, amount)
        if amount > maximum:
            violations.append("超过获准的业务上限。")
        if amount % step:
            violations.append("增量与获准步长不一致。")
        if n + amount > d:
            violations.append("预计净数量超过固定总量。")
        result = value(amount) if n + amount <= d else None
        rows.append({
            "id": key, "title": title, "increment": amount, "feasible": not violations,
            "value": _round_dec(result), "delta_pp": _round_dec(result - value(0)) if result is not None else None,
            "meets_target": not violations and meets(amount),
            "shortfall": max(0, needed - amount), "deduplicated": duplicates, "violations": violations,
            "cost": _round_dec(Decimal(costs["unit_price"]) * amount) if priced else None,
            "risk": "当前缺口可能持续" if not amount else "需核对可回收数量与固定总量假设",
        })
        options.append(OptionDef(option_id=key, summary=title, is_baseline=not amount, levers={"increment": amount},
                                 trade_offs=violations))
    # Use the existing worksheet contract. Keep an authorized copy only in this revision:
    # the generic shareable worksheet repository has no Run/source read guard.
    parameters = [
        Parameter(key=f.key, label=f.label, value=v, unit=f.unit, dimension=f.dimension,
                  provenance="assumption" if f.key == "increment" else "measured",
                  range=(0, maximum) if f.key == "increment" else (v, v),
                  source=control["source"] if f.key == "increment" else card["fact_bundle"])
        for f, v in zip(MODEL.facts, (n, d, 0), strict=True)
    ]
    worksheet = Worksheet(worksheet_id=worksheet_id, problem=MODEL.title, parameters=parameters, options=options,
                          formulas=MODEL.formulas, hard_constraints=MODEL.hard_constraints, ui_metrics=MODEL.ui_metrics,
                          ranking_mode="lexicographic", outcome_key="projected",
                          notes=["三个方案互斥。请按已核对的资源约束与偏好选择。"])
    return {
        "options": rows, "worksheet": worksheet.model_dump(mode="json"),
        "goal": {"target": str(target), "required_increment": needed, "required_total": n + needed,
                 "reachable": needed <= maximum, "shortfall": max(0, needed - maximum),
                 "back_substituted": _round_dec(value(needed)) if needed + n <= d else None},
        "sensitivity": {"label": "假设范围", "step_pp": _round_dec(value(step) - value(0), "0.0001"),
                        "lower": _round_dec(value(0)), "upper": _round_dec(value(maximum))},
        "unknowns": ([] if priced else ["缺少成本依据，仅比较业务数量与指标。"]) +
                    ["试验能否实现所填增量有待现场验证。"],
    }
