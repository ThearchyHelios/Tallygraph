"""Generic, domain-agnostic metric monitoring baseline & rule engine (`policy.py`).

Zero manufacturing or customer-specific logic. Supports all 10 structured rule capabilities:
1. Fixed threshold (`fixed_threshold`: lt / lte / gt / gte / between / outside)
2. Period-over-period change (`period_over_period` / `previous_period`, explicit `pp` vs `pct` vs `abs`)
3. YoY / same-period comparison (`yoy_same_period`, configurable `lag_periods`)
4. Same-weekday last week comparison (`same_weekday_prev_week`, lag = 7 days)
5. Consecutive N-period breach (`consecutive >= 1`, missing/blocked periods never fake normal or recovery)
6. Rolling statistical baseline (`rolling_baseline` / `rolling_median_mad`: median + 1.4826*MAD robust z)
7. Historical same-weekday median (`same_weekday_median`: lookback_weeks, min_points + closest real base period)
8. Anomaly recovery threshold (`recover_pp` / `recover_pct` / `recover_value` for `recover_periods`)
9. Missing data detection (`missing_data`)
10. Delayed data detection (`delayed_data` via settlement lag deadline)

Strict guarantees:
- Strictly separates percentage-point (`pp`) vs relative percentage (`pct`) vs absolute (`abs`) changes.
- Strictly backward-looking: baseline calculation uses ONLY points strictly before `target_period`
  (zero future data leakage in both online evaluation and historical replay).
- Insufficient history (`< min_points`) NEVER falsely claims "normal".
"""
from __future__ import annotations

import math

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.semantics.windows import calendar_category, history_start, period_days

MAD_NORMAL_SCALE = 1.4826

SUPPORTED_BASELINE_KINDS = frozenset({
    "fixed_threshold",
    "previous_period",
    "period_over_period",
    "same_weekday_prev_week",
    "yoy_same_period",
    "rolling_baseline",
    "rolling_median_mad",
    "same_weekday_median",
})
SUPPORTED_DIRECTIONS = frozenset({"down", "up", "both"})
SUPPORTED_CHANGE_UNITS = frozenset({"pp", "pct", "abs"})
SUPPORTED_THRESHOLD_OPS = frozenset({"lt", "lte", "gt", "gte", "between", "outside"})


def _opt_int(mapping: Mapping[str, Any] | None, key: str, default: int) -> int:
    if not mapping or key not in mapping or mapping[key] is None:
        return default
    raw = mapping[key]
    if isinstance(raw, str) and not raw.strip():
        return default
    return int(raw)


def _r4(v: float | None) -> float | None:
    if v is None:
        return None
    return float(Decimal(str(v)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _r2(v: float | None) -> float | None:
    if v is None:
        return None
    return float(Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _parse_iso_date(period: str) -> date | None:
    try:
        return date.fromisoformat(str(period).strip()[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class SeriesPoint:
    """Single historical metric reading for a settled period."""

    period: str
    value: float | None
    calendar_tag: str = ""
    quality_blocked: bool = False
    observed_at: datetime | None = None


@dataclass
class RuleEvalResult:
    """Complete deterministic output of evaluating one period against a watch's baseline & rule."""

    period: str
    value: float | None
    unit: str
    baseline_kind: str
    change_unit: Literal["pp", "pct", "abs"]
    expected_value: float | None
    actual_base_period: str | None
    actual_base_value: float | None
    delta_vs_expected: float | None
    delta_vs_actual_base: float | None
    pct_change_vs_expected: float | None
    robust_z: float | None
    history_points_used: int
    min_points_required: int
    raw_breached: bool
    triggered: bool
    recovered: bool
    direction: str
    gate_status: str
    consecutive_breach_count: int
    consecutive_recover_count: int
    severity: str
    reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "value": _r4(self.value),
            "unit": self.unit,
            "baseline_kind": self.baseline_kind,
            "change_unit": self.change_unit,
            "expected_value": _r4(self.expected_value),
            "actual_base_period": self.actual_base_period,
            "actual_base_value": _r4(self.actual_base_value),
            "delta_vs_expected": _r4(self.delta_vs_expected),
            "delta_vs_actual_base": _r4(self.delta_vs_actual_base),
            "pct_change_vs_expected": _r4(self.pct_change_vs_expected),
            "robust_z": _r4(self.robust_z),
            "history_points_used": self.history_points_used,
            "min_points_required": self.min_points_required,
            "raw_breached": self.raw_breached,
            "triggered": self.triggered,
            "recovered": self.recovered,
            "direction": self.direction,
            "gate_status": self.gate_status,
            "consecutive_breach_count": self.consecutive_breach_count,
            "consecutive_recover_count": self.consecutive_recover_count,
            "severity": self.severity,
            "reasons": list(self.reasons),
            "details": dict(self.details),
        }


def validate_policy_config(
    *,
    baseline_config: Mapping[str, Any] | None,
    rule_config: Mapping[str, Any] | None,
    budget_config: Mapping[str, Any] | None = None,
    unit: str = "",
) -> list[dict[str, Any]]:
    """Validate structured baseline, rule & budget configs and return structured issues."""
    issues: list[dict[str, Any]] = []
    b_cfg = dict(baseline_config or {})
    r_cfg = dict(rule_config or {})
    bud = dict(budget_config or {})

    b_kind = str(b_cfg.get("kind") or "same_weekday_median").strip().lower()
    if b_kind not in SUPPORTED_BASELINE_KINDS:
        issues.append({
            "code": "invalid_baseline_kind",
            "field": "baseline.kind",
            "blocking": True,
            "message": f"不支持的基准类型「{b_kind}」，可选：{', '.join(sorted(SUPPORTED_BASELINE_KINDS))}",
        })

    direction = str(r_cfg.get("direction") or "down").strip().lower()
    if direction not in SUPPORTED_DIRECTIONS:
        issues.append({
            "code": "invalid_rule_direction",
            "field": "rule.direction",
            "blocking": True,
            "message": f"不支持的监控方向「{direction}」，可选：down / up / both",
        })

    change_unit = _resolve_change_unit(r_cfg, unit)
    explicit_unit = str(r_cfg.get("change_unit") or "").strip().lower()
    if explicit_unit and explicit_unit not in SUPPORTED_CHANGE_UNITS:
        issues.append({
            "code": "invalid_change_unit",
            "field": "rule.change_unit",
            "blocking": True,
            "message": f"不支持的变化量单位「{change_unit}」，必须显式区分 pp（百分点）、pct（百分比变化）或 abs（绝对值）",
        })

    consecutive = _opt_int(r_cfg, "consecutive", 1)
    if consecutive < 1 or consecutive > 30:
        issues.append({
            "code": "invalid_consecutive",
            "field": "rule.consecutive",
            "blocking": True,
            "message": "连续异常期数 rule.consecutive 必须在 1 到 30 之间",
        })

    recover_periods = _opt_int(r_cfg, "recover_periods", 2)
    if recover_periods < 1 or recover_periods > 30:
        issues.append({
            "code": "invalid_recover_periods",
            "field": "rule.recover_periods",
            "blocking": True,
            "message": "恢复期数 rule.recover_periods 必须在 1 到 30 之间",
        })

    keys = ["threshold_delta"]
    if change_unit in ("pp", "pct"):
        if direction in ("down", "both"):
            keys.append(f"drop_{change_unit}")
        if direction in ("up", "both"):
            keys.append(f"rise_{change_unit}")
    has_delta_th = any(r_cfg.get(k) is not None for k in keys)

    if b_kind == "fixed_threshold":
        op = str(r_cfg.get("op") or ("lt" if direction == "down" else "gt")).strip().lower()
        if op not in SUPPORTED_THRESHOLD_OPS:
            issues.append({
                "code": "invalid_threshold_op",
                "field": "rule.op",
                "blocking": True,
                "message": f"不支持的固定阈值运算符「{op}」",
            })
        if op in ("between", "outside"):
            if r_cfg.get("lower") is None or r_cfg.get("upper") is None:
                issues.append({
                    "code": "missing_threshold_bounds",
                    "field": "rule.lower",
                    "blocking": True,
                    "message": "between / outside 固定阈值规则必须同时提供 lower 和 upper",
                })
        elif r_cfg.get("threshold") is None and r_cfg.get("value") is None:
            issues.append({
                "code": "missing_threshold_value",
                "field": "rule.threshold",
                "blocking": True,
                "message": "固定阈值规则必须提供 rule.threshold（或 rule.value）",
            })
    elif b_kind in ("rolling_baseline", "rolling_median_mad"):
        z_th = r_cfg.get("z_threshold")
        if z_th is None and not has_delta_th:
            issues.append({
                "code": "missing_rolling_threshold",
                "field": "rule.z_threshold",
                "blocking": True,
                "message": "滚动基准规则必须提供 z_threshold 或变化幅度阈值（drop_pp / drop_pct / threshold_delta）",
            })
    else:
        if not has_delta_th and r_cfg.get("z_threshold") is None:
            issues.append({
                "code": "missing_change_threshold",
                "field": f"rule.{keys[-1]}",
                "blocking": True,
                "message": "请指定与比较单位和方向匹配的变化阈值（" + "、".join(keys) + "）",
            })

    issues.extend(validate_budget_limits(bud, seconds_minimum=5))
    return issues


def validate_budget_limits(budget: Mapping[str, Any], *, seconds_minimum: float = 1) -> list[dict[str, Any]]:
    """Apply identical admission rules to an ad hoc check and a frozen watch."""
    issues = []
    for field, floor in {
        "max_queries": 1, "max_depth": 0, "max_hops": 0, "max_source_requests": 0,
        "max_llm_calls": 0, "max_seconds": seconds_minimum,
    }.items():
        value = budget.get(field)
        if value is None:
            continue
        try:
            numeric = float(value) if field == "max_seconds" else int(str(value))
            if isinstance(value, bool) or not math.isfinite(numeric) or numeric < floor:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            issues.append({
                "code": "invalid_budget", "field": f"budget.{field}", "blocking": True,
                "message": f"请为 {field} 指定不小于 {floor:g} 的有效" + ("秒数" if field == "max_seconds" else "整数"),
            })
    return issues


def _resolve_change_unit(rule_config: Mapping[str, Any], metric_unit: str) -> Literal["pp", "pct", "abs"]:
    explicit = str(rule_config.get("change_unit") or "").strip().lower()
    if explicit in ("pp", "pct", "abs"):
        return explicit  # type: ignore[return-value]
    if any(rule_config.get(k) is not None for k in ("drop_pp", "rise_pp", "recover_pp")):
        return "pp"
    if any(rule_config.get(k) is not None for k in ("drop_pct", "rise_pct", "recover_pct")):
        return "pct"
    return "pp" if "%" in str(metric_unit or "") else "abs"


def _select_closest_real_point(points: Sequence[SeriesPoint], target_val: float) -> SeriesPoint | None:
    """Pick the real historical point closest to `target_val`, tie-breaking to most recent date."""
    valid = [p for p in points if p.value is not None]
    if not valid:
        return None
    # Sort by (abs(val - target_val), descending period string)
    best = min(valid, key=lambda p: (abs(float(p.value) - target_val), ""))
    best_dist = abs(float(best.value) - target_val)
    tied = [p for p in valid if abs(abs(float(p.value) - target_val) - best_dist) <= 1e-9]
    tied.sort(key=lambda p: p.period, reverse=True)
    return tied[0]


def _check_data_delay(
    target_period: str,
    *,
    as_of_dt: datetime | None,
    latest_data_period: str | None,
    timezone_name: str,
    settlement_lag_hours: float | None,
    grain: str = "day",
) -> tuple[bool, str | None]:
    """Detect whether settled data for `target_period` is overdue beyond `settlement_lag_hours`."""
    if settlement_lag_hours is None or as_of_dt is None:
        return False, None
    try:
        t_date = period_days(target_period, grain)[1]
    except ValueError:
        return False, None
    tz = ZoneInfo(timezone_name)
    # Period ends at local midnight of (t_date + 1 day)
    period_close_local = datetime(t_date.year, t_date.month, t_date.day, tzinfo=tz) + timedelta(days=1)
    deadline_utc = (period_close_local + timedelta(hours=float(settlement_lag_hours))).astimezone(timezone.utc)
    ref_utc = as_of_dt if as_of_dt.tzinfo else as_of_dt.replace(tzinfo=timezone.utc)
    if ref_utc >= deadline_utc:
        if latest_data_period is None or latest_data_period < target_period:
            overdue_h = round((ref_utc - deadline_utc).total_seconds() / 3600.0, 2)
            return True, f"统计期 {target_period} 已超过结算截止时间 {overdue_h} 小时仍未就绪（最新数据仅到 {latest_data_period or '无'}）"
    return False, None


def evaluate_observation_point(
    *,
    target_period: str,
    target_value: float | None,
    history: Sequence[SeriesPoint],
    baseline_config: Mapping[str, Any],
    rule_config: Mapping[str, Any],
    unit: str = "%",
    grain: str = "day",
    timezone_name: str = "Asia/Shanghai",
    target_calendar_tag: str = "",
    prev_consecutive_breach: int = 0,
    prev_consecutive_recover: int = 0,
    has_active_incident: bool = False,
    quality_blocked: bool = False,
    quality_block_reason: str = "",
    as_of_dt: datetime | None = None,
    latest_data_period: str | None = None,
    pre_expected_value: float | None = None,
    pre_actual_base_period: str | None = None,
    pre_actual_base_value: float | None = None,
) -> RuleEvalResult:
    """Deterministically evaluate a single settled period strictly against prior history (`p.period < target_period`)."""
    b_cfg = dict(baseline_config or {})
    r_cfg = dict(rule_config or {})
    b_kind = str(b_cfg.get("kind") or "same_weekday_median").strip().lower()
    direction = str(r_cfg.get("direction") or "down").strip().lower()
    change_unit = _resolve_change_unit(r_cfg, unit)
    consecutive_req = max(1, _opt_int(r_cfg, "consecutive", 1))
    recover_req = max(1, _opt_int(r_cfg, "recover_periods", 2))

    # 1. Data quality blocker ALWAYS stops before business anomaly evaluation
    if quality_blocked:
        return RuleEvalResult(
            period=target_period,
            value=target_value,
            unit=unit,
            baseline_kind=b_kind,
            change_unit=change_unit,
            expected_value=pre_expected_value,
            actual_base_period=pre_actual_base_period,
            actual_base_value=pre_actual_base_value,
            delta_vs_expected=None,
            delta_vs_actual_base=None,
            pct_change_vs_expected=None,
            robust_z=None,
            history_points_used=0,
            min_points_required=0,
            raw_breached=False,
            triggered=False,
            recovered=False,
            direction=direction,
            gate_status="data_quality_blocked",
            consecutive_breach_count=prev_consecutive_breach if has_active_incident else 0,
            consecutive_recover_count=0,
            severity="info",
            reasons=[quality_block_reason or "数据质量门禁未通过，阻断异常判定与自动归因。"],
        )

    # 2. Missing / delayed data check (missing data NEVER counts as normal or recovery!)
    if target_value is None:
        lag_h = r_cfg.get("settlement_lag_hours")
        is_delayed, delay_msg = _check_data_delay(
            target_period,
            as_of_dt=as_of_dt,
            latest_data_period=latest_data_period,
            timezone_name=timezone_name,
            grain=grain,
            settlement_lag_hours=float(lag_h) if lag_h is not None else None,
        )
        g_status = "delayed_data" if is_delayed else "missing_data"
        msg = delay_msg if is_delayed and delay_msg else f"统计期 {target_period} 指标数据缺失，不计入连续业务异常也不触发自动恢复。"
        return RuleEvalResult(
            period=target_period,
            value=None,
            unit=unit,
            baseline_kind=b_kind,
            change_unit=change_unit,
            expected_value=None,
            actual_base_period=None,
            actual_base_value=None,
            delta_vs_expected=None,
            delta_vs_actual_base=None,
            pct_change_vs_expected=None,
            robust_z=None,
            history_points_used=0,
            min_points_required=0,
            raw_breached=False,
            triggered=False,
            recovered=False,
            direction=direction,
            gate_status=g_status,
            consecutive_breach_count=prev_consecutive_breach if has_active_incident else 0,
            consecutive_recover_count=0,
            severity="warning" if is_delayed else "info",
            reasons=[msg],
        )

    # 3. Strictly filter prior valid, non-blocked, comparable-calendar history (ZERO future leakage!)
    prior = [
        p
        for p in history
        if p.period < target_period
        and p.value is not None
        and not p.quality_blocked
        and (calendar_category(p.calendar_tag) == calendar_category(target_calendar_tag))
    ]
    prior.sort(key=lambda p: p.period)

    expected_val: float | None = None
    actual_base_pt: SeriesPoint | None = None
    robust_z: float | None = None
    hist_used = 0
    min_req = _opt_int(b_cfg, "min_points", 1)
    reasons: list[str] = []
    details: dict[str, Any] = {}

    t_date = _parse_iso_date(target_period)

    if b_kind == "fixed_threshold":
        min_req = 0
        expected_val = float(r_cfg["threshold"]) if r_cfg.get("threshold") is not None else (
            float(r_cfg["value"]) if r_cfg.get("value") is not None else None
        )
        actual_base_pt = prior[-1] if prior else None
        hist_used = len(prior)

    elif b_kind in ("previous_period", "period_over_period"):
        lag = max(1, _opt_int(b_cfg, "lag_periods", 1))
        min_req = lag
        if grain in ("month", "week"):
            first, _ = period_days(target_period, grain)
            want_p = history_start(first, grain, 0, lag).isoformat()
            if grain == "month":
                want_p = want_p[:7]
            actual_base_pt = next((p for p in prior if p.period == want_p), None)
        elif len(prior) >= lag:
            actual_base_pt = prior[-lag]
        if actual_base_pt is not None:
            expected_val = float(actual_base_pt.value)
            hist_used = 1

    elif b_kind == "same_weekday_prev_week":
        min_req = 1
        if t_date is not None:
            want_p = (t_date - timedelta(days=7)).isoformat()
            actual_base_pt = next((p for p in prior if p.period == want_p), None)
            if actual_base_pt is not None:
                expected_val = float(actual_base_pt.value)
                hist_used = 1

    elif b_kind == "yoy_same_period":
        min_req = 1
        default_lag_days = 364 if grain == "day" else (52 * 7 if grain == "week" else 365)
        lag_periods = b_cfg.get("lag_periods")
        if lag_periods is not None:
            lag_n = max(1, int(lag_periods))
            if len(prior) >= lag_n:
                actual_base_pt = prior[-lag_n]
                expected_val = float(actual_base_pt.value)
                hist_used = 1
        elif grain == "month":
            first, _ = period_days(target_period, grain)
            want_p = first.replace(year=first.year - 1).isoformat()[:7]
            actual_base_pt = next((p for p in prior if p.period == want_p), None)
            if actual_base_pt is not None:
                expected_val = float(actual_base_pt.value)
                hist_used = 1
        elif t_date is not None:
            want_p = (t_date - timedelta(days=default_lag_days)).isoformat()
            actual_base_pt = next((p for p in prior if p.period == want_p), None)
            if actual_base_pt is not None:
                expected_val = float(actual_base_pt.value)
                hist_used = 1

    elif b_kind == "same_weekday_median":
        lookback_weeks = max(1, _opt_int(b_cfg, "lookback_weeks", 8))
        min_req = max(1, _opt_int(b_cfg, "min_points", 4))
        if t_date is not None:
            min_date = t_date - timedelta(days=lookback_weeks * 7)
            same_wd = [
                p
                for p in prior
                if (pd := _parse_iso_date(p.period)) is not None
                and pd >= min_date
                and pd.weekday() == t_date.weekday()
            ]
            hist_used = len(same_wd)
            if hist_used >= min_req:
                vals = [float(p.value) for p in same_wd if p.value is not None]
                expected_val = float(median(vals))
                actual_base_pt = _select_closest_real_point(same_wd, expected_val)
                mad = float(median([abs(v - expected_val) for v in vals]))
                sigma = MAD_NORMAL_SCALE * mad
                if sigma > 1e-12:
                    robust_z = (target_value - expected_val) / sigma
                elif abs(target_value - expected_val) > 1e-9:
                    robust_z = 99.0 if target_value > expected_val else -99.0
                else:
                    robust_z = 0.0
                details["mad"] = _r4(mad)
                details["sigma_hat"] = _r4(sigma)
                details["sample_periods"] = [p.period for p in same_wd]

    elif b_kind in ("rolling_baseline", "rolling_median_mad"):
        lookback_p = max(2, _opt_int(b_cfg, "lookback_periods", 14))
        min_req = max(2, _opt_int(b_cfg, "min_points", 7))
        window = prior[-lookback_p:]
        hist_used = len(window)
        if hist_used >= min_req:
            vals = [float(p.value) for p in window if p.value is not None]
            expected_val = float(median(vals))
            actual_base_pt = _select_closest_real_point(window, expected_val)
            mad = float(median([abs(v - expected_val) for v in vals]))
            sigma = MAD_NORMAL_SCALE * mad
            if sigma > 1e-12:
                robust_z = (target_value - expected_val) / sigma
            elif abs(target_value - expected_val) > 1e-9:
                robust_z = 99.0 if target_value > expected_val else -99.0
            else:
                robust_z = 0.0
            details["mad"] = _r4(mad)
            details["sigma_hat"] = _r4(sigma)
            details["lookback_periods"] = lookback_p

    # Insufficient historical baseline points -> NEVER falsely mark "normal"!
    if b_kind != "fixed_threshold" and expected_val is None:
        return RuleEvalResult(
            period=target_period,
            value=target_value,
            unit=unit,
            baseline_kind=b_kind,
            change_unit=change_unit,
            expected_value=None,
            actual_base_period=actual_base_pt.period if actual_base_pt else None,
            actual_base_value=actual_base_pt.value if actual_base_pt else None,
            delta_vs_expected=None,
            delta_vs_actual_base=None,
            pct_change_vs_expected=None,
            robust_z=None,
            history_points_used=hist_used,
            min_points_required=min_req,
            raw_breached=False,
            triggered=False,
            recovered=False,
            direction=direction,
            gate_status="insufficient_history",
            consecutive_breach_count=0,
            consecutive_recover_count=0,
            severity="info",
            reasons=[
                f"历史可比样本不足（需要 {min_req} 期，当前仅 {hist_used} 期），无法完成基准判断，不宣称指标正常。"
            ],
            details=details,
        )

    # 4. Compute both expected-delta and closest-real-base-delta + relative percentage change
    delta_exp = (target_value - expected_val) if expected_val is not None else None
    delta_actual = (
        (target_value - float(actual_base_pt.value))
        if (actual_base_pt is not None and actual_base_pt.value is not None)
        else None
    )
    pct_exp = (
        ((target_value - expected_val) * 100.0 / abs(expected_val))
        if (expected_val is not None and abs(expected_val) > 1e-12)
        else None
    )

    # 5. Evaluate breach & recovery conditions
    raw_breached = False
    within_recovery = False

    if b_kind == "fixed_threshold":
        op = str(r_cfg.get("op") or ("lt" if direction == "down" else "gt")).strip().lower()
        th = float(r_cfg["threshold"]) if r_cfg.get("threshold") is not None else float(r_cfg.get("value", 0.0))
        if op == "lt":
            raw_breached = target_value < th - 1e-9
            rec_v = float(r_cfg.get("recover_value", th))
            within_recovery = target_value >= rec_v - 1e-9
        elif op == "lte":
            raw_breached = target_value <= th + 1e-9
            rec_v = float(r_cfg.get("recover_value", th))
            within_recovery = target_value > rec_v + 1e-9
        elif op == "gt":
            raw_breached = target_value > th + 1e-9
            rec_v = float(r_cfg.get("recover_value", th))
            within_recovery = target_value <= rec_v + 1e-9
        elif op == "gte":
            raw_breached = target_value >= th - 1e-9
            rec_v = float(r_cfg.get("recover_value", th))
            within_recovery = target_value < rec_v - 1e-9
        elif op == "between":
            lo_v, hi_v = float(r_cfg["lower"]), float(r_cfg["upper"])
            raw_breached = lo_v <= target_value <= hi_v
            within_recovery = not raw_breached
        elif op == "outside":
            lo_v, hi_v = float(r_cfg["lower"]), float(r_cfg["upper"])
            raw_breached = target_value < lo_v - 1e-9 or target_value > hi_v + 1e-9
            within_recovery = not raw_breached
        if raw_breached:
            reasons.append(f"当前值 {_r2(target_value)}{unit} 触发固定阈值条件（{op} {th}）")
    else:
        # Pick the metric change quantity matching explicit `change_unit` (pp vs pct vs abs)
        metric_change = pct_exp if change_unit == "pct" else delta_exp
        change_label = "%" if change_unit == "pct" else (" 个百分点" if change_unit == "pp" else f" {unit}")

        # Previously frozen versions may contain fields for more than one unit.
        # Match the explicit unit first so stale percentage points never win.
        def threshold(direction_key: str, fallback: str) -> float | None:
            key = f"{direction_key}_{change_unit}"
            if change_unit == "abs" or r_cfg.get(key) is None:
                key = fallback
            return float(r_cfg[key]) if r_cfg.get(key) is not None else None

        drop_th = threshold("drop", "threshold_delta")
        rise_th = threshold("rise", "threshold_delta")
        z_th = float(r_cfg["z_threshold"]) if r_cfg.get("z_threshold") is not None else None

        breach_by_delta = False
        breach_by_z = False

        if metric_change is not None:
            if direction in ("down", "both") and drop_th is not None and metric_change <= -abs(drop_th) + 1e-9:
                breach_by_delta = True
                reasons.append(
                    f"相对基准（{_r2(expected_val)}{unit}）下降 {_r2(abs(metric_change))}{change_label}，"
                    f"超过阈值 {abs(drop_th)}{change_label}"
                )
            if direction in ("up", "both") and rise_th is not None and metric_change >= abs(rise_th) - 1e-9:
                breach_by_delta = True
                reasons.append(
                    f"相对基准（{_r2(expected_val)}{unit}）上升 {_r2(abs(metric_change))}{change_label}，"
                    f"超过阈值 {abs(rise_th)}{change_label}"
                )

        if z_th is not None and robust_z is not None:
            if direction == "down" and robust_z <= -abs(z_th) + 1e-9:
                breach_by_z = True
                reasons.append(f"稳健 Z 分数 {_r2(robust_z)} 低于阈值 -{abs(z_th)}")
            elif direction == "up" and robust_z >= abs(z_th) - 1e-9:
                breach_by_z = True
                reasons.append(f"稳健 Z 分数 {_r2(robust_z)} 高于阈值 +{abs(z_th)}")
            elif direction == "both" and abs(robust_z) >= abs(z_th) - 1e-9:
                breach_by_z = True
                reasons.append(f"稳健 Z 分数 |{_r2(robust_z)}| 超过阈值 {abs(z_th)}")

        # If both delta threshold and z threshold are configured, require both if `require_both=True`, else either
        if r_cfg.get("require_both_delta_and_z") and drop_th is not None and z_th is not None:
            raw_breached = breach_by_delta and breach_by_z
        else:
            raw_breached = breach_by_delta or breach_by_z

        # Recovery threshold (default: within recover_pp / recover_pct of baseline, or not breached)
        rec_th = threshold("recover", "recover_abs")
        if not raw_breached:
            if rec_th is not None and metric_change is not None:
                if direction == "down":
                    within_recovery = metric_change >= -abs(rec_th) - 1e-9
                elif direction == "up":
                    within_recovery = metric_change <= abs(rec_th) + 1e-9
                else:
                    within_recovery = abs(metric_change) <= abs(rec_th) + 1e-9
            else:
                within_recovery = True

    # 6. Consecutive streak & recovery state transitions
    if raw_breached:
        consec_breach = prev_consecutive_breach + 1
        consec_recover = 0
    else:
        consec_breach = 0
        consec_recover = (prev_consecutive_recover + 1) if (has_active_incident and within_recovery) else 0

    triggered = raw_breached and consec_breach >= consecutive_req
    recovered = has_active_incident and (not raw_breached) and (consec_recover >= recover_req)

    if triggered:
        gate_status = "breached"
        # Severity escalation check
        esc_th = r_cfg.get("escalate_pp") or r_cfg.get("escalate_pct")
        if esc_th is not None and delta_exp is not None and abs(delta_exp) >= abs(float(esc_th)):
            severity = "critical"
        elif consec_breach >= consecutive_req + 1:
            severity = "high"
        else:
            severity = "warning"
        if consecutive_req > 1:
            reasons.append(f"已连续 {consec_breach} 期越线（要求连续 {consecutive_req} 期），触发异常")
    elif raw_breached:
        gate_status = "warning"
        severity = "info"
        reasons.append(f"首次/未满连续阈值越线（当前连续 {consec_breach}/{consecutive_req} 期），继续观察")
    elif recovered:
        gate_status = "recovered"
        severity = "info"
        reasons.append(f"连续 {consec_recover} 期回到恢复阈值内，判定指标已恢复（根因确认状态独立保留）")
    else:
        gate_status = "normal"
        severity = "info"

    return RuleEvalResult(
        period=target_period,
        value=target_value,
        unit=unit,
        baseline_kind=b_kind,
        change_unit=change_unit,
        expected_value=expected_val,
        actual_base_period=actual_base_pt.period if actual_base_pt else None,
        actual_base_value=actual_base_pt.value if actual_base_pt else None,
        delta_vs_expected=delta_exp,
        delta_vs_actual_base=delta_actual,
        pct_change_vs_expected=pct_exp,
        robust_z=robust_z,
        history_points_used=hist_used,
        min_points_required=min_req,
        raw_breached=raw_breached,
        triggered=triggered,
        recovered=recovered,
        direction=direction,
        gate_status=gate_status,
        consecutive_breach_count=consec_breach,
        consecutive_recover_count=consec_recover,
        severity=severity,
        reasons=reasons,
        details=details,
    )
