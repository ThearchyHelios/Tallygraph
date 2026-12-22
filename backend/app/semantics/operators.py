"""Typed operators for an authorized ratio plan. Only legacy inputs know the old names."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.semantics.periods import CalendarBinding, PeriodAssignment, blocking_issue

PERIOD_ALIASES = {
    "": "business_date",
    "shift_start_date": "interval_start",
    "shift_end_date": "interval_end",
    "factory_calendar": "calendar_lookup",
}
DENOMINATOR_ALIASES = {
    "": "by_grain",
    "pre_aggregate_by_grain": "by_grain",
    "distinct_day_capacity": "once_per_period",
    "naive_row_sum": "additive",
}


@dataclass(frozen=True)
class RatioOperators:
    period: PeriodAssignment
    denominator: str
    once_per_period: bool
    repeated: bool
    adjustment_date: str
    issues: tuple[dict[str, Any], ...]

    @classmethod
    def resolve(
        cls, bindings: Mapping[str, Any], rules: Mapping[str, Any], identity: tuple[str, ...]
    ) -> "RatioOperators":
        issues = []
        requested = str(rules.get("cross_day_attribution") or "").strip()
        strategy = PERIOD_ALIASES.get(requested, requested)
        period = PeriodAssignment("business_date", identity[0])
        if strategy in ("interval_start", "interval_end"):
            role = "start_ts_column" if strategy == "interval_start" else "end_ts_column"
            if bindings.get(role):
                period = PeriodAssignment(strategy, bindings[role], identity)
            else:
                issues.append(blocking_issue("INTERVAL_BINDING_REQUIRED", "period_assignment", role))
        elif strategy == "calendar_lookup":
            try:
                cal = CalendarBinding.from_dict(bindings.get("calendar") or {})
                period = PeriodAssignment(strategy, identity[0], identity, calendar=cal)
            except ValueError:
                issues.append(blocking_issue("CALENDAR_BINDING_REQUIRED", "period_assignment", "calendar"))
        elif strategy != "business_date":
            issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "period_assignment", "strategy"))

        adjustment = str(rules.get("deduction_date_rule") or "").strip()
        if adjustment not in ("", "registration_date", "occurrence_date"):
            issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "deduction", "strategy"))

        mode = str(rules.get("capacity_dedup_rule") or "").strip()
        mode = DENOMINATOR_ALIASES.get(mode, mode)
        if mode not in ("by_grain", "once_per_period", "additive"):
            issues.append(blocking_issue("STRATEGY_UNSUPPORTED", "denominator", "strategy"))
        column = bindings["denominator_col"]
        daily = bindings.get("denominator_day_col")
        repeated = bool(bindings.get("denominator_is_capacity_ceiling")) and mode != "additive"
        if mode == "once_per_period" and not daily:
            issues.append(blocking_issue("DENOMINATOR_BINDING_REQUIRED", "denominator", "denominator_day_col"))
        once = mode == "once_per_period" or (repeated and column == daily)
        if once and daily:
            column = daily
        return cls(period, column, once, repeated, adjustment, tuple(issues))


def check_join_path(
    objects: list[str], dimensions: list[str], pairs: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """A same-named child in another parent must never receive this adjustment."""
    left, right = [k for k, _ in pairs], [v for _, v in pairs]
    missing = [col for col in objects if col not in left]
    if missing:
        return [blocking_issue("JOIN_PATH_INCOMPLETE", "deduction", *missing)]
    if len(set(left)) != len(left) or len(set(right)) != len(right) or not set(left) <= set(dimensions):
        return [blocking_issue("JOIN_PATH_INVALID", "deduction", "join_pairs")]
    return []
