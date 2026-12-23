"""Generic metric quality contracts, trust grading, SQL risk analysis & pure hygiene helpers.

Strictly generic and domain-agnostic — zero customer names or customer-specific SQL.
All domain tables/formulas enter via `SemanticMetric` definitions or declarative `ReconciliationSpec`.

Data quality grading hierarchy:
- `static_risk_hint`: Static SQL template pattern warning (not yet proven numerically wrong).
- `verified_calc_error`: Confirmed calculation defect (corroborated multi-row capacity duplication,
  cross-period loss contamination, join fan-out duplication, physical bound violation, or
  independent/expected/dual-run reconciliation mismatch) -> HARD BLOCKER for attribution & alerting.
- `insufficient_data`: Missing data, unsettled period, missing sub-grain, zero denominator,
  missing loss scope, missing master data -> HARD BLOCKER for business drop conclusions & alerting.
- `comparability_conflict`: Caliber hash drift, timezone mismatch, calendar mismatch -> HARD BLOCKER.
- `unverified_warning`: Calculation ran without independent verification source -> marked
  `trust_level="unverified_observational"`, never promoted to `verified_trusted`.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
import re
import unicodedata
from typing import Any, Literal
from zoneinfo import ZoneInfo

import sqlglot
from sqlglot import exp

from app.data.semantic_metrics import confirmed_metric_links
from app.db.models_metrics import SemanticMetric
from app.semantics.periods import PeriodAssignment
from app.semantics.measures import Measure

DEFAULT_TOLERANCE_PP = Decimal("0.01")
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
_ISO_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_PERIOD_DAYS_SLOT_RE = re.compile(r"\{\{\s*period_days\s*\}\}", re.IGNORECASE)
_AVG_CALL_RE = re.compile(r"\bAVG\s*\(", re.IGNORECASE)

IssueCategory = Literal[
    "static_risk_hint",
    "verified_calc_error",
    "insufficient_data",
    "comparability_conflict",
    "unverified_warning",
    "ok",
]
TrustLevel = Literal[
    "verified_trusted",
    "unverified_observational",
    "blocked_calc_error",
    "blocked_insufficient_data",
]

_CALC_ERROR_CODES = frozenset({
    "physical_out_of_bounds",
    "reconciliation_mismatch",
    "dual_run_mismatch",
    "duplicate_grain_rows",
    "conflicting_grain_capacity",
    "join_fanout_detected",
    "verified_row_multiplied_period_cap",
    "verified_cross_period_loss_contamination",
})
_INSUFFICIENT_DATA_CODES = frozenset({
    "no_data",
    "unsettled_period",
    "incomplete_period",
    "missing_grain_key",
    "missing_required_parameter",
    "missing_master_data",
    "missing_loss_scope",
    "missing_numerator_or_denominator",
    "zero_denominator",
})
_COMPARABILITY_CONFLICT_CODES = frozenset({
    "same_period",
    "timezone_mismatch",
    "caliber_changed",
    "window_length_mismatch",
    "calendar_incomparable",
    "metric_not_enabled",
})
_STATIC_HINT_CODES = frozenset({
    "template_row_multiplied_period_cap",
    "template_unscoped_aux_cte",
    "template_multi_join_fanout",
    "template_avg_of_ratios",
})


def classify_issue_category(
    code: str,
    status: str,
    blocking: bool,
) -> IssueCategory:
    """Deterministically classify a DataQualityCheck into the quality severity taxonomy."""
    if status == "pass":
        return "ok"
    if code in _CALC_ERROR_CODES:
        return "verified_calc_error"
    if code in _INSUFFICIENT_DATA_CODES:
        return "insufficient_data"
    if code in _COMPARABILITY_CONFLICT_CODES:
        return "comparability_conflict"
    if code in _STATIC_HINT_CODES:
        return "verified_calc_error" if (blocking and status == "fail") else "static_risk_hint"
    if code in ("unverified_no_independent_check", "percentage_only_unreconciled", "default_factor_applied"):
        return "unverified_warning"
    if blocking and status == "fail":
        return "insufficient_data"
    return "unverified_warning"


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None
    try:
        d = Decimal(str(val).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, AttributeError):
        return None


_STRICT_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


def parse_numeric_reference(
    val: Any,
    *,
    unit: str = "",
    field: str = "expected_value",
) -> Decimal | None:
    """Strictly parse an external reference value into `None` (unprovided) or exact `Decimal` (including 0).

    - Normalizes Unicode full-width digits/dots/signs/percent (`NFKC`).
    - Accepts trailing `%` ONLY for percentage metrics (`"%" in unit`), normalizing `"95%"` and `"95"`
      to the exact same `Decimal("95")`.
    - Raises `ValueError` for ANY non-empty invalid value (never silently drops to `None`).
    """
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"字段「{field}」不能为布尔值，请输入有效数字。")
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"字段「{field}」数值非法（NaN/Infinity）。")
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"字段「{field}」数值非法（NaN/Infinity）。")
        return Decimal(str(val))

    raw_s = unicodedata.normalize("NFKC", str(val)).strip()
    if raw_s == "":
        return None

    clean_s = raw_s.replace(",", "").replace(" ", "")
    has_pct = clean_s.endswith("%")
    if has_pct:
        if "%" not in str(unit or ""):
            raise ValueError(
                f"字段「{field}」包含百分号「{raw_s}」，但当前指标单位为「{unit or '无单位'}」，请填写与指标口径一致的数值。"
            )
        clean_s = clean_s[:-1].strip()
        if clean_s.endswith("%"):
            raise ValueError(f"字段「{field}」格式无效（重复百分号「{raw_s}」），请填写如 95 或 95%。")

    if not _STRICT_NUM_RE.match(clean_s):
        hint = "（百分比指标支持如 95 或 95%）" if "%" in str(unit or "") else ""
        raise ValueError(f"字段「{field}」取值「{raw_s}」无法解析为有效数字{hint}。")

    try:
        dec = Decimal(clean_s)
    except InvalidOperation as exc:
        raise ValueError(f"字段「{field}」取值「{raw_s}」无法解析为有效数字。") from exc
    if not dec.is_finite():
        raise ValueError(f"字段「{field}」取值「{raw_s}」超出有效数值范围。")
    return dec


def parse_tolerance_pp(
    val: Any,
    *,
    default: Decimal = DEFAULT_TOLERANCE_PP,
    field: str = "tolerance_pp",
) -> Decimal:
    """Parse tolerance strictly distinguishing unprovided (`None`/`""`) from valid zero (`0`)."""
    if val is None:
        return default
    if isinstance(val, bool):
        raise ValueError(f"字段「{field}」不能为布尔值，请填写 0~100 的非负数字。")
    if isinstance(val, str):
        norm = unicodedata.normalize("NFKC", val).strip()
        if norm == "":
            return default
        clean = norm.replace(",", "").replace(" ", "")
        if not _STRICT_NUM_RE.match(clean):
            raise ValueError(f"字段「{field}」取值「{val}」无法解析为有效数字（0 表示严格零容差）。")
        dec = Decimal(clean)
    elif isinstance(val, Decimal):
        dec = val
    elif isinstance(val, (int, float)):
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            raise ValueError(f"字段「{field}」数值非法。")
        dec = Decimal(str(val))
    else:
        raise ValueError(f"字段「{field}」取值类型不受支持。")
    if not dec.is_finite() or dec < 0 or dec > Decimal("100"):
        raise ValueError(f"字段「{field}」须在 0 到 100 之间（当前：{dec}）。")
    return dec


def _round_dec(val: Decimal | None, places: str = "0.01") -> str | None:
    if val is None:
        return None
    return str(val.quantize(Decimal(places), rounding=ROUND_HALF_UP))


def _canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Data Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricDefinitionSnapshot:
    """Frozen version & dependency fingerprint of a SemanticMetric at check time."""

    metric_id: str
    metric_key: str
    metric_name: str
    metric_version: int
    calc_mode: str
    source_id: str
    table_name: str
    unit: str
    default_time_grain: str
    date_column: str
    timezone: str
    definition_hash: str
    dependency_hash: str
    captured_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_id": self.metric_id,
            "metric_key": self.metric_key,
            "metric_name": self.metric_name,
            "metric_version": self.metric_version,
            "calc_mode": self.calc_mode,
            "source_id": self.source_id,
            "table_name": self.table_name,
            "unit": self.unit,
            "default_time_grain": self.default_time_grain,
            "date_column": self.date_column,
            "timezone": self.timezone,
            "definition_hash": self.definition_hash,
            "dependency_hash": self.dependency_hash,
            "captured_at": self.captured_at,
        }


@dataclass(frozen=True)
class DataQualityCheck:
    """Single deterministic data-quality or comparability check result."""

    code: str
    category: str
    status: Literal["pass", "warn", "fail", "unknown"]
    blocking: bool
    message: str
    period: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    issue_category: IssueCategory | None = None

    @property
    def resolved_issue_category(self) -> IssueCategory:
        if self.issue_category is not None:
            return self.issue_category
        return classify_issue_category(self.code, self.status, self.blocking)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "category": self.category,
            "issue_category": self.resolved_issue_category,
            "status": self.status,
            "blocking": self.blocking,
            "period": self.period,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class RatioCalcResult:
    """Result of exact Decimal numerator / denominator ratio calculation."""

    numerator: Decimal | None
    denominator: Decimal | None
    value: Decimal | None
    scale: Literal["percent", "ratio", "raw"]
    expected: Decimal | None = None
    diff_pp: Decimal | None = None
    within_tolerance: bool | None = None
    issues: tuple[DataQualityCheck, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "numerator": str(self.numerator) if self.numerator is not None else None,
            "denominator": str(self.denominator) if self.denominator is not None else None,
            "value": _round_dec(self.value, "0.0001"),
            "value_display": _round_dec(self.value, "0.01"),
            "scale": self.scale,
            "expected": str(self.expected) if self.expected is not None else None,
            "diff_pp": _round_dec(self.diff_pp, "0.0001"),
            "within_tolerance": self.within_tolerance,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass(frozen=True)
class IntervalUnionResult:
    """Result of clipping and unioning time intervals within a bounded window."""

    merged_intervals: tuple[tuple[datetime, datetime], ...]
    raw_total_seconds: float
    union_seconds: float
    overlap_seconds: float
    concurrent_multi_cause_seconds: float
    clipped_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "merged_count": len(self.merged_intervals),
            "merged_intervals": [
                [s.isoformat(), e.isoformat()] for s, e in self.merged_intervals
            ],
            "raw_total_seconds": round(self.raw_total_seconds, 3),
            "union_seconds": round(self.union_seconds, 3),
            "overlap_seconds": round(self.overlap_seconds, 3),
            "concurrent_multi_cause_seconds": round(self.concurrent_multi_cause_seconds, 3),
            "clipped_count": self.clipped_count,
        }


@dataclass
class ReconciliationSpec:
    """Generic declarative spec for independent grain, deduction, master-data & ratio verification."""

    fact_table: str
    period_column: str
    scope_columns: dict[str, str] = field(default_factory=dict)
    grain_columns: list[str] = field(default_factory=list)
    valid_filter_sql: str = ""
    sub_grain_column: str | None = None
    expected_sub_grains: list[str] = field(default_factory=list)
    numerator_sql: str | None = None
    denominator_sql: str | None = None
    deduction_table: str | None = None
    deduction_period_column: str | None = None
    deduction_scope_columns: dict[str, str] = field(default_factory=dict)
    deduction_amount_sql: str | None = None
    factor_lookup_table: str | None = None
    factor_lookup_deduction_key: str | None = None
    factor_lookup_key: str | None = None
    factor_lookup_value_column: str | None = None
    factor_default_value: float | None = None
    master_table: str | None = None
    master_join_columns: dict[str, str] = field(default_factory=dict)
    master_required_columns: list[str] = field(default_factory=list)
    fact_required_positive_columns: list[str] = field(default_factory=list)
    allow_split_rows_in_grain: bool = False
    split_row_key_columns: list[str] = field(default_factory=list)
    denominator_dedup_column: str | None = None
    denominator_dedup_grain: list[str] = field(default_factory=list)
    scale: Literal["percent", "ratio", "raw"] = "percent"
    physical_bounds: tuple[float, float] | None = (0.0, 100.0)
    percentage_only: bool = False
    period_assignment: PeriodAssignment | None = None
    measure: dict[str, Any] | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ReconciliationSpec":
        bounds = raw.get("physical_bounds")
        parsed_bounds: tuple[float, float] | None
        if bounds is None:
            parsed_bounds = None
        elif isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            parsed_bounds = (float(bounds[0]), float(bounds[1]))
        else:
            parsed_bounds = (0.0, 100.0)
        return cls(
            fact_table=str(raw.get("fact_table") or "").strip(),
            period_column=str(raw.get("period_column") or "").strip(),
            scope_columns={str(k): str(v) for k, v in (raw.get("scope_columns") or {}).items()},
            grain_columns=[str(c) for c in (raw.get("grain_columns") or []) if str(c).strip()],
            valid_filter_sql=str(raw.get("valid_filter_sql") or "").strip(),
            sub_grain_column=str(raw.get("sub_grain_column") or "").strip() or None,
            expected_sub_grains=[str(x) for x in (raw.get("expected_sub_grains") or []) if str(x).strip()],
            numerator_sql=str(raw.get("numerator_sql") or "").strip() or None,
            denominator_sql=str(raw.get("denominator_sql") or "").strip() or None,
            deduction_table=str(raw.get("deduction_table") or "").strip() or None,
            deduction_period_column=str(raw.get("deduction_period_column") or "").strip() or None,
            deduction_scope_columns={
                str(k): str(v) for k, v in (raw.get("deduction_scope_columns") or {}).items()
            },
            deduction_amount_sql=str(raw.get("deduction_amount_sql") or "").strip() or None,
            factor_lookup_table=str(raw.get("factor_lookup_table") or "").strip() or None,
            factor_lookup_deduction_key=str(raw.get("factor_lookup_deduction_key") or "").strip() or None,
            factor_lookup_key=str(raw.get("factor_lookup_key") or "").strip() or None,
            factor_lookup_value_column=str(raw.get("factor_lookup_value_column") or "").strip() or None,
            factor_default_value=(
                float(raw["factor_default_value"]) if raw.get("factor_default_value") is not None else None
            ),
            master_table=str(raw.get("master_table") or "").strip() or None,
            master_join_columns={str(k): str(v) for k, v in (raw.get("master_join_columns") or {}).items()},
            master_required_columns=[
                str(c) for c in (raw.get("master_required_columns") or []) if str(c).strip()
            ],
            fact_required_positive_columns=[
                str(c) for c in (raw.get("fact_required_positive_columns") or []) if str(c).strip()
            ],
            allow_split_rows_in_grain=bool(raw.get("allow_split_rows_in_grain", False)),
            split_row_key_columns=[
                str(c) for c in (raw.get("split_row_key_columns") or []) if str(c).strip()
            ],
            denominator_dedup_column=str(raw.get("denominator_dedup_column") or "").strip() or None,
            denominator_dedup_grain=[
                str(c) for c in (raw.get("denominator_dedup_grain") or []) if str(c).strip()
            ],
            scale=str(raw.get("scale") or "percent"),  # type: ignore[arg-type]
            physical_bounds=parsed_bounds,
            measure=asdict(Measure.from_dict(raw["measure"])) if raw.get("measure") is not None else None,
            percentage_only=bool(raw.get("percentage_only", False)),
            period_assignment=(PeriodAssignment.from_dict(raw["period_assignment"])
                               if raw.get("period_assignment") is not None else None),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize losslessly for replayable `verification_context` snapshots."""
        return {
            "fact_table": self.fact_table,
            "period_column": self.period_column,
            **({"period_assignment": self.period_assignment.to_dict()} if self.period_assignment else {}),
            "scope_columns": dict(self.scope_columns or {}),
            "grain_columns": list(self.grain_columns or []),
            "valid_filter_sql": self.valid_filter_sql,
            "sub_grain_column": self.sub_grain_column,
            "expected_sub_grains": list(self.expected_sub_grains or []),
            "numerator_sql": self.numerator_sql,
            "denominator_sql": self.denominator_sql,
            "deduction_table": self.deduction_table,
            "deduction_period_column": self.deduction_period_column,
            "deduction_scope_columns": dict(self.deduction_scope_columns or {}),
            "deduction_amount_sql": self.deduction_amount_sql,
            "factor_lookup_table": self.factor_lookup_table,
            "factor_lookup_deduction_key": self.factor_lookup_deduction_key,
            "factor_lookup_key": self.factor_lookup_key,
            "factor_lookup_value_column": self.factor_lookup_value_column,
            "factor_default_value": self.factor_default_value,
            "master_table": self.master_table,
            "master_join_columns": dict(self.master_join_columns or {}),
            "master_required_columns": list(self.master_required_columns or []),
            "fact_required_positive_columns": list(self.fact_required_positive_columns or []),
            "allow_split_rows_in_grain": bool(self.allow_split_rows_in_grain),
            "split_row_key_columns": list(self.split_row_key_columns or []),
            "denominator_dedup_column": self.denominator_dedup_column,
            "denominator_dedup_grain": list(self.denominator_dedup_grain or []),
            "scale": self.scale,
            "physical_bounds": list(self.physical_bounds) if self.physical_bounds is not None else None,
            "percentage_only": bool(self.percentage_only),
            **({"measure": self.measure} if self.measure else {}),
        }


@dataclass
class PeriodCalculation:
    """Trusted calculation & reconciliation summary for one period."""

    period: str
    value: Decimal | None = None
    gross_numerator: Decimal | None = None
    numerator: Decimal | None = None
    denominator: Decimal | None = None
    deduction: Decimal | None = None
    independent_value: Decimal | None = None
    reference_value: Decimal | None = None
    expected_value: Decimal | None = None
    diff_from_expected_pp: Decimal | None = None
    diff_from_reference_pp: Decimal | None = None
    diff_from_independent_pp: Decimal | None = None
    unit: str = ""
    row_count: int | None = None
    unique_grain_count: int | None = None
    observed_sub_grains: list[str] = field(default_factory=list)
    default_fallback_rows: int = 0
    percentage_only: bool = False
    reconciled: bool | None = None
    sql: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "value": _round_dec(self.value, "0.0001"),
            "value_display": _round_dec(self.value, "0.01"),
            "gross_numerator": str(self.gross_numerator) if self.gross_numerator is not None else None,
            "numerator": str(self.numerator) if self.numerator is not None else None,
            "denominator": str(self.denominator) if self.denominator is not None else None,
            "deduction": str(self.deduction) if self.deduction is not None else None,
            "independent_value": _round_dec(self.independent_value, "0.0001"),
            "reference_value": _round_dec(self.reference_value, "0.0001"),
            "expected_value": str(self.expected_value) if self.expected_value is not None else None,
            "diff_from_expected_pp": _round_dec(self.diff_from_expected_pp, "0.0001"),
            "diff_from_reference_pp": _round_dec(self.diff_from_reference_pp, "0.0001"),
            "diff_from_independent_pp": _round_dec(self.diff_from_independent_pp, "0.0001"),
            "unit": self.unit,
            "row_count": self.row_count,
            "unique_grain_count": self.unique_grain_count,
            "observed_sub_grains": list(self.observed_sub_grains),
            "default_fallback_rows": self.default_fallback_rows,
            "percentage_only": self.percentage_only,
            "reconciled": self.reconciled,
        }


@dataclass
class ReconciliationReport:
    """Complete reconciliation output: version fingerprint, calculation, quality grading & blocking verdict."""

    metric_key: str
    metric_name: str
    unit: str
    time_grain: str
    timezone: str
    scope: dict[str, Any]
    base_period: str
    target_period: str
    definition_snapshot: MetricDefinitionSnapshot
    base: PeriodCalculation
    target: PeriodCalculation
    delta: Decimal | None
    tolerance_pp: Decimal
    expected_source: str
    reference_metric_key: str | None
    quality_status: Literal["passed", "passed_with_warnings", "blocked"]
    blocks_attribution: bool
    comparability_verdict: Literal["comparable", "conditional", "incomparable"]
    checks: list[DataQualityCheck] = field(default_factory=list)
    missing_items: list[dict[str, Any]] = field(default_factory=list)
    discrepancies: list[dict[str, Any]] = field(default_factory=list)
    trust_level: TrustLevel = "unverified_observational"
    independently_verified: bool = False
    checked_at: str = field(default_factory=_utc_iso)

    @property
    def blockers(self) -> list[DataQualityCheck]:
        return [c for c in self.checks if c.blocking and c.status == "fail"]

    @property
    def warnings(self) -> list[DataQualityCheck]:
        return [c for c in self.checks if c.status == "warn" or (c.status == "fail" and not c.blocking)]

    @property
    def issue_buckets(self) -> dict[str, list[dict[str, Any]]]:
        buckets: dict[str, list[dict[str, Any]]] = {
            "static_risk_hint": [],
            "verified_calc_error": [],
            "insufficient_data": [],
            "comparability_conflict": [],
            "unverified_warning": [],
        }
        for c in self.checks:
            cat = c.resolved_issue_category
            if cat in buckets:
                buckets[cat].append(c.to_dict())
        return buckets

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric_key": self.metric_key,
            "metric_name": self.metric_name,
            "unit": self.unit,
            "time_grain": self.time_grain,
            "timezone": self.timezone,
            "scope": dict(self.scope),
            "base_period": self.base_period,
            "target_period": self.target_period,
            "definition_snapshot": self.definition_snapshot.to_dict(),
            "base": self.base.to_dict(),
            "target": self.target.to_dict(),
            "delta": _round_dec(self.delta, "0.0001"),
            "delta_display": _round_dec(self.delta, "0.01"),
            "tolerance_pp": str(self.tolerance_pp),
            "expected_source": self.expected_source,
            "reference_metric_key": self.reference_metric_key,
            "quality_status": self.quality_status,
            "trust_level": self.trust_level,
            "independently_verified": self.independently_verified,
            "blocks_attribution": self.blocks_attribution,
            "comparability_verdict": self.comparability_verdict,
            "blocker_codes": [b.code for b in self.blockers],
            "blockers": [b.to_dict() for b in self.blockers],
            "warnings": [w.to_dict() for w in self.warnings],
            "issue_buckets": self.issue_buckets,
            "checks": [c.to_dict() for c in self.checks],
            "missing_items": list(self.missing_items),
            "discrepancies": list(self.discrepancies),
            "checked_at": self.checked_at,
        }


# ---------------------------------------------------------------------------
# 1. Metric Definition & Dependency Fingerprinting
# ---------------------------------------------------------------------------


def snapshot_metric_definition(
    metric: SemanticMetric | Mapping[str, Any],
    *,
    dependency_metrics: Sequence[SemanticMetric | Mapping[str, Any]] = (),
    entities: Sequence[Any] = (),
    timezone_name: str = "Asia/Shanghai",
) -> MetricDefinitionSnapshot:
    """Compute a deterministic SHA-256 fingerprint of a SemanticMetric and its confirmed dependencies."""

    def _get(obj: Any, attr: str, default: Any = "") -> Any:
        if isinstance(obj, Mapping):
            return obj.get(attr, default)
        return getattr(obj, attr, default)

    dims_raw = _get(metric, "dimensions", []) or []
    norm_dims = sorted(
        [
            {
                "key": str(d.get("key") or "").strip(),
                "column": str(d.get("column") or "").strip(),
                "entity_key": str(d.get("entity_key") or "").strip(),
            }
            for d in dims_raw
            if isinstance(d, Mapping)
        ],
        key=lambda x: x["key"],
    )
    confirmed_links = (
        confirmed_metric_links(metric)
        if not isinstance(metric, Mapping)
        else [
            dict(lk)
            for lk in (_get(metric, "links", []) or [])
            if isinstance(lk, Mapping) and str(lk.get("status") or "confirmed") == "confirmed"
        ]
    )
    norm_links = sorted(
        [
            {
                "kind": str(lk.get("kind") or ""),
                "target_metric_key": str(lk.get("target_metric_key") or ""),
                "role": str(lk.get("role") or ""),
                "entity_key": str(lk.get("entity_key") or ""),
                "status": str(lk.get("status") or "confirmed"),
            }
            for lk in confirmed_links
        ],
        key=lambda x: (x["kind"], x["target_metric_key"], x["role"]),
    )

    def_payload = {
        "key": str(_get(metric, "key", "")),
        "version": int(_get(metric, "version", 1) or 1),
        "calc_mode": str(_get(metric, "calc_mode", "expression") or "expression"),
        "source_id": str(_get(metric, "source_id", "")),
        "table_name": str(_get(metric, "table_name", "")),
        "sql_expression": str(_get(metric, "sql_expression", "") or "").strip(),
        "sql_template": str(_get(metric, "sql_template", "") or "").strip(),
        "date_column": str(_get(metric, "date_column", "") or "").strip(),
        "filter_sql": str(_get(metric, "filter_sql", "") or "").strip(),
        "unit": str(_get(metric, "unit", "") or "").strip(),
        "default_time_grain": str(_get(metric, "default_time_grain", "day") or "day").strip(),
        "dimensions": norm_dims,
        "timezone": timezone_name,
    }

    dep_metrics_payload = sorted(
        [
            {
                "key": str(_get(dm, "key", "")),
                "version": int(_get(dm, "version", 1) or 1),
                "source_id": str(_get(dm, "source_id", "")),
                "sql_expression": str(_get(dm, "sql_expression", "") or "").strip(),
                "sql_template": str(_get(dm, "sql_template", "") or "").strip(),
            }
            for dm in dependency_metrics
        ],
        key=lambda x: x["key"],
    )
    referenced_ekeys = {d["entity_key"] for d in norm_dims if d["entity_key"]}
    dep_entities_payload = sorted(
        [
            {
                "key": str(_get(ent, "key", "")),
                "relations": [
                    r
                    for r in (_get(ent, "relations", []) or [])
                    if isinstance(r, Mapping) and str(r.get("status") or "confirmed") == "confirmed"
                ],
                "event_bindings": [
                    eb
                    for eb in (_get(ent, "event_bindings", []) or [])
                    if isinstance(eb, Mapping) and str(eb.get("status") or "confirmed") == "confirmed"
                ],
            }
            for ent in entities
            if not referenced_ekeys or str(_get(ent, "key", "")) in referenced_ekeys
        ],
        key=lambda x: x["key"],
    )
    dep_payload = {
        "confirmed_links": norm_links,
        "dependency_metrics": dep_metrics_payload,
        "entities": dep_entities_payload,
    }

    return MetricDefinitionSnapshot(
        metric_id=str(_get(metric, "id", "")),
        metric_key=def_payload["key"],
        metric_name=str(_get(metric, "name", "") or def_payload["key"]),
        metric_version=def_payload["version"],
        calc_mode=def_payload["calc_mode"],
        source_id=def_payload["source_id"],
        table_name=def_payload["table_name"],
        unit=def_payload["unit"],
        default_time_grain=def_payload["default_time_grain"],
        date_column=def_payload["date_column"],
        timezone=timezone_name,
        definition_hash=_canonical_sha256(def_payload),
        dependency_hash=_canonical_sha256(dep_payload),
        captured_at=_utc_iso(),
    )


# ---------------------------------------------------------------------------
# 2. Pure Temporal, Interval Union, Deduplication, Static SQL & Ratio Math
# ---------------------------------------------------------------------------


def assign_production_date(
    event_ts: datetime | str,
    *,
    timezone_name: str = "Asia/Shanghai",
    day_cutoff_hour: int = 8,
) -> str:
    """Map an event timestamp to its ISO production date respecting timezone and shift day-cutoff."""
    tz = ZoneInfo(timezone_name)
    if isinstance(event_ts, str):
        dt = datetime.fromisoformat(event_ts.replace("Z", "+00:00"))
    else:
        dt = event_ts
    if dt.tzinfo is None:
        local_dt = dt.replace(tzinfo=tz)
    else:
        local_dt = dt.astimezone(tz)
    if day_cutoff_hour > 0 and local_dt.hour < day_cutoff_hour:
        return (local_dt - timedelta(days=1)).date().isoformat()
    return local_dt.date().isoformat()


def _parse_dt(val: datetime | str, tz: ZoneInfo) -> datetime:
    if isinstance(val, datetime):
        return val.replace(tzinfo=tz) if val.tzinfo is None else val.astimezone(tz)
    dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
    return dt.replace(tzinfo=tz) if dt.tzinfo is None else dt.astimezone(tz)


def merge_time_intervals(
    intervals: Sequence[Mapping[str, Any] | tuple[datetime | str, datetime | str]],
    *,
    window_start: datetime | str | None = None,
    window_end: datetime | str | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> IntervalUnionResult:
    """Clip intervals to `[window_start, window_end]` and compute their exact union & overlap."""
    tz = ZoneInfo(timezone_name)
    w_start = _parse_dt(window_start, tz) if window_start is not None else None
    w_end = _parse_dt(window_end, tz) if window_end is not None else None

    clipped: list[tuple[datetime, datetime, str]] = []
    clipped_count = 0
    for item in intervals:
        if isinstance(item, Mapping):
            raw_s = item.get("start") or item.get("start_time") or item.get("event_time")
            raw_e = item.get("end") or item.get("end_time")
            cause = str(item.get("cause") or item.get("event_type") or "")
        else:
            raw_s, raw_e = item
            cause = ""
        if raw_s is None or raw_e is None:
            continue
        s = _parse_dt(raw_s, tz)
        e = _parse_dt(raw_e, tz)
        if e <= s:
            continue
        orig_s, orig_e = s, e
        if w_start is not None:
            s = max(s, w_start)
        if w_end is not None:
            e = min(e, w_end)
        if e <= s:
            continue
        if s != orig_s or e != orig_e:
            clipped_count += 1
        clipped.append((s, e, cause))

    if not clipped:
        return IntervalUnionResult((), 0.0, 0.0, 0.0, 0.0, clipped_count)

    raw_total = sum((e - s).total_seconds() for s, e, _ in clipped)
    clipped.sort(key=lambda x: (x[0], x[1]))

    merged: list[tuple[datetime, datetime]] = []
    cur_s, cur_e = clipped[0][0], clipped[0][1]
    for s, e, _ in clipped[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            merged.append((cur_s, cur_e))
            cur_s, cur_e = s, e
    merged.append((cur_s, cur_e))
    union_sec = sum((e - s).total_seconds() for s, e in merged)

    points: list[tuple[datetime, int, str]] = []
    for s, e, c in clipped:
        points.append((s, 1, c))
        points.append((e, -1, c))
    points.sort(key=lambda x: (x[0], x[1]))
    active: list[str] = []
    concurrent_multi_cause = 0.0
    for idx, (pt, delta_flag, cause) in enumerate(points):
        if idx > 0 and pt > points[idx - 1][0]:
            distinct_causes = {c for c in active if c}
            if len(distinct_causes) >= 2:
                concurrent_multi_cause += (pt - points[idx - 1][0]).total_seconds()
        if delta_flag == 1:
            active.append(cause)
        else:
            if cause in active:
                active.remove(cause)

    return IntervalUnionResult(
        merged_intervals=tuple(merged),
        raw_total_seconds=raw_total,
        union_seconds=union_sec,
        overlap_seconds=max(0.0, raw_total - union_sec),
        concurrent_multi_cause_seconds=concurrent_multi_cause,
        clipped_count=clipped_count,
    )


def deduplicate_versioned_records(
    records: Sequence[Mapping[str, Any]],
    *,
    key_fn: Callable[[Mapping[str, Any]], Any],
    version_fn: Callable[[Mapping[str, Any]], Any],
) -> tuple[list[dict[str, Any]], int]:
    """Keep only the latest revision per logical record key (e.g. updated work order)."""
    best: dict[Any, tuple[Any, dict[str, Any]]] = {}
    dropped = 0
    for rec in records:
        k = key_fn(rec)
        ver = version_fn(rec)
        if k not in best:
            best[k] = (ver, dict(rec))
        else:
            dropped += 1
            if ver >= best[k][0]:
                best[k] = (ver, dict(rec))
    return [entry[1] for entry in best.values()], dropped


def inspect_sql_template_risks(
    sql_template: str,
    *,
    date_column: str = "",
    dialect: str | None = None,
    unit: str = "",
) -> list[DataQualityCheck]:
    """Static hygiene analyzer for multi-table SQL templates (table-name-agnostic).

    Detects:
    1. `template_row_multiplied_period_cap`: `SUM(... {{period_days}} ...)` risking per-row full-period duplication.
    2. `template_unscoped_aux_cte`: Auxiliary `SUM(...)` CTE lacking date constraints in GROUP BY / WHERE.
    3. `template_multi_join_fanout`: Main `SUM(...)` query joining >=2 tables/non-unique sources without pre-aggregation.
    4. `template_avg_of_ratios`: `AVG(...)` aggregation on a percentage metric (can distort multi-entity/multi-shift weighting).
    """
    tpl = str(sql_template or "").strip()
    if not tpl:
        return []
    findings: list[DataQualityCheck] = []

    probe = re.sub(r"\{\{\s*select_dims\s*\}\}\s*,?", "", tpl, flags=re.IGNORECASE)
    probe = re.sub(r"(?:\bAND\s+)?\{\{\s*and_where\s*\}\}", "", probe, flags=re.IGNORECASE)
    probe = re.sub(r"(?:\bWHERE\s+)?\{\{\s*where\s*\}\}", "", probe, flags=re.IGNORECASE)
    probe = re.sub(r"(?:\bGROUP\s+BY\s+)?\{\{\s*group_by\s*\}\}", "", probe, flags=re.IGNORECASE)
    probe = re.sub(r"(?:\bORDER\s+BY\s+)?\{\{\s*order_by\s*\}\}", "", probe, flags=re.IGNORECASE)
    probe = _PERIOD_DAYS_SLOT_RE.sub("_al_period_days_slot", probe)
    probe = re.sub(r"\{\{\s*(?:date_from|date_to)\s*\}\}", "'2026-01-01'", probe, flags=re.IGNORECASE)
    probe = re.sub(r"\{\{\s*limit\s*\}\}", "100", probe, flags=re.IGNORECASE)
    read_d = "postgres" if dialect in ("postgres", "postgresql") else (dialect or "sqlite")
    try:
        tree = sqlglot.parse_one(probe, read=read_d)
    except Exception:  # noqa: BLE001
        try:
            tree = sqlglot.parse_one(probe)
        except Exception:  # noqa: BLE001
            tree = None

    if tree is not None:
        if _PERIOD_DAYS_SLOT_RE.search(tpl) and any(
            col.name == "_al_period_days_slot"
            for div in tree.find_all(exp.Div)
            for agg in div.expression.find_all(exp.Sum)
            for col in agg.find_all(exp.Column)
        ):
            findings.append(DataQualityCheck(
                code="template_row_multiplied_period_cap", category="caliber_definition", status="warn",
                blocking=False, issue_category="static_risk_hint",
                message="分母在逐行求和中引用周期天数，请核对数值是否可按行累加。",
            ))
        grouped_ctes: set[str] = set()
        date_tokens = ("date", "day", "rq", "sj", "time", "period", "dt", "month", "week", "_ts", "timestamp")
        for cte in tree.find_all(exp.CTE):
            cte_name = str(cte.alias_or_name or "").lower()
            cte_sql = cte.this.sql(dialect=read_d) if cte.this is not None else ""
            has_sum = bool(list(cte.find_all(exp.Sum)))
            grp = cte.this.find(exp.Group) if cte.this is not None else None
            if grp is not None:
                grouped_ctes.add(cte_name)
            if not (date_column and has_sum and grp is not None):
                continue
            grp_cols = [str(c.name or "").lower() for c in grp.find_all(exp.Column)]
            where_node = cte.this.find(exp.Where) if cte.this is not None else None
            where_cols = [str(c.name or "").lower() for c in where_node.find_all(exp.Column)] if where_node else []
            has_date_in_grp_or_where = any(
                any(tok in col for tok in date_tokens) for col in (*grp_cols, *where_cols)
            )
            has_date_slot = any(
                s in cte_sql.lower() for s in ("2026-01-01", "date_from", "date_to")
            )
            if not has_date_in_grp_or_where and not has_date_slot:
                findings.append(
                    DataQualityCheck(
                        code="template_unscoped_aux_cte",
                        category="time_scope_consistency",
                        status="warn",
                        blocking=False,
                        issue_category="static_risk_hint",
                        message=(
                            f"检测到汇总 CTE「{cte_name}」包含 SUM 聚合但 GROUP BY/WHERE 均缺少时间维度约束，"
                            "跨表关联时可能混入跨期数据或在多行场景下发生关联膨胀。"
                        ),
                        details={"cte_name": cte_name, "group_by_columns": grp_cols},
                    )
                )

        # Detect multi-table raw JOIN fan-out in outer SELECT with SUM(...)
        outer_select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        if outer_select is not None:
            outer_joins = list(outer_select.args.get("joins") or [])
            outer_has_sum = bool(list(outer_select.find_all(exp.Sum)))
            if outer_has_sum and len(outer_joins) >= 2:
                raw_joined: list[str] = []
                for j in outer_joins:
                    tbl = j.this
                    tname = str(tbl.name if isinstance(tbl, exp.Table) else "").lower()
                    if tname and tname not in grouped_ctes:
                        raw_joined.append(tname)
                if raw_joined:
                    findings.append(
                        DataQualityCheck(
                            code="template_multi_join_fanout",
                            category="granularity",
                            status="warn",
                            blocking=False,
                            issue_category="static_risk_hint",
                            message=(
                                f"外层 SUM 查询直接关联了未预聚合表（{', '.join(raw_joined)}），"
                                "存在多表关联导致重复聚合的风险，建议先按唯一键预聚合再关联。"
                            ),
                            details={"unaggregated_joined_tables": raw_joined},
                        )
                    )

    if "%" in str(unit or "") and _AVG_CALL_RE.search(tpl) and "SUM(" not in tpl.upper():
        findings.append(
            DataQualityCheck(
                code="template_avg_of_ratios",
                category="caliber_definition",
                status="warn",
                blocking=False,
                issue_category="static_risk_hint",
                message="百分比指标使用 AVG 函数计算算术平均值，不同分组或对象汇总时可能偏离分子分母加权口径。",
            )
        )

    return findings


def reconcile_ratio_values(
    numerator: Decimal | int | float | None,
    denominator: Decimal | int | float | None,
    *,
    scale: Literal["percent", "ratio", "raw"] = "percent",
    physical_bounds: tuple[float, float] | None = (0.0, 100.0),
    expected: Decimal | int | float | None = None,
    tolerance_pp: Decimal = DEFAULT_TOLERANCE_PP,
    period: str | None = None,
) -> RatioCalcResult:
    """Compute numerator / denominator in full Decimal precision, checking bounds and expected value."""
    num = _to_decimal(numerator)
    den = _to_decimal(denominator)
    exp_val = _to_decimal(expected)
    issues: list[DataQualityCheck] = []

    if num is None or den is None:
        issues.append(
            DataQualityCheck(
                code="missing_numerator_or_denominator",
                category="reconciliation",
                status="fail",
                blocking=True,
                issue_category="insufficient_data",
                period=period,
                message="分子或分母为空，无法独立复算比率指标（不以 0 替代）。",
            )
        )
        return RatioCalcResult(num, den, None, scale, exp_val, None, False if exp_val is not None else None, tuple(issues))

    if den <= 0:
        issues.append(
            DataQualityCheck(
                code="zero_denominator",
                category="reconciliation",
                status="fail",
                blocking=True,
                issue_category="insufficient_data",
                period=period,
                message=f"分母为 {den}（<= 0），指标无定义，返回空值并阻止归因。",
                details={"denominator": str(den)},
            )
        )
        return RatioCalcResult(num, den, None, scale, exp_val, None, False if exp_val is not None else None, tuple(issues))

    mult = Decimal("100") if scale == "percent" else Decimal("1")
    val = (num * mult) / den

    if physical_bounds is not None:
        lo, hi = Decimal(str(physical_bounds[0])), Decimal(str(physical_bounds[1]))
        if val < lo or val > hi:
            issues.append(
                DataQualityCheck(
                    code="physical_out_of_bounds",
                    category="reconciliation",
                    status="fail",
                    blocking=True,
                    issue_category="verified_calc_error",
                    period=period,
                    message=(
                        f"计算值 {_round_dec(val)} 超出合理物理区间 [{lo}, {hi}]，"
                        "可能存在分子分母口径错位、主数据错误或重复累加，已阻止归因。"
                    ),
                    details={"value": _round_dec(val, "0.0001"), "bounds": [str(lo), str(hi)]},
                )
            )

    diff_pp: Decimal | None = None
    within_tol: bool | None = None
    if exp_val is not None:
        raw_diff = val - exp_val
        diff_pp = (raw_diff * Decimal("100")) if scale == "ratio" else raw_diff
        within_tol = abs(diff_pp) <= tolerance_pp
        if not within_tol:
            issues.append(
                DataQualityCheck(
                    code="reconciliation_mismatch",
                    category="reconciliation",
                    status="fail",
                    blocking=True,
                    issue_category="verified_calc_error",
                    period=period,
                    message=(
                        f"系统值 {_round_dec(val)} 与独立期望值 {_round_dec(exp_val)} 偏差 "
                        f"{_round_dec(diff_pp)} 个百分点，超过容差 {tolerance_pp} 个百分点。"
                    ),
                    details={
                        "computed": _round_dec(val, "0.0001"),
                        "expected": str(exp_val),
                        "diff_pp": _round_dec(diff_pp, "0.0001"),
                        "tolerance_pp": str(tolerance_pp),
                    },
                )
            )

    return RatioCalcResult(
        numerator=num,
        denominator=den,
        value=val,
        scale=scale,
        expected=exp_val,
        diff_pp=diff_pp,
        within_tolerance=within_tol,
        issues=tuple(issues),
    )


# ---------------------------------------------------------------------------
# 3. Period Comparability & Settlement Gate
# ---------------------------------------------------------------------------


def _parse_period_span(period_str: str, grain: str) -> tuple[date | None, date | None]:
    raw = str(period_str or "").strip()
    if _ISO_DATE_RE.match(raw):
        d = date.fromisoformat(raw)
        if grain == "week":
            return d, d + timedelta(days=6)
        return d, d
    m = _ISO_MONTH_RE.match(raw)
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        start = date(yr, mo, 1)
        nxt = date(yr + 1, 1, 1) if mo == 12 else date(yr, mo + 1, 1)
        return start, nxt - timedelta(days=1)
    return None, None


def evaluate_period_comparability(
    base_period: str,
    target_period: str,
    *,
    grain: str = "day",
    as_of_date: date | str | None = None,
    base_definition_hash: str | None = None,
    target_definition_hash: str | None = None,
    base_timezone: str = "Asia/Shanghai",
    target_timezone: str = "Asia/Shanghai",
    calendar_tags: Mapping[str, str] | None = None,
    base_data_max_date: date | str | None = None,
    target_data_max_date: date | str | None = None,
) -> list[DataQualityCheck]:
    """Evaluate comparability, settlement, timezone, caliber consistency, and calendar alignment."""
    checks: list[DataQualityCheck] = []

    if str(base_period).strip() == str(target_period).strip():
        checks.append(
            DataQualityCheck(
                code="same_period",
                category="comparability",
                status="fail",
                blocking=True,
                issue_category="comparability_conflict",
                message=f"基期与目标期相同（{base_period}），无法开展两期对比。",
            )
        )
        return checks

    if base_timezone != target_timezone:
        checks.append(
            DataQualityCheck(
                code="timezone_mismatch",
                category="comparability",
                status="fail",
                blocking=True,
                issue_category="comparability_conflict",
                message=f"两期时区不一致（基期 {base_timezone} vs 本期 {target_timezone}），禁止直接对比。",
            )
        )

    if base_definition_hash and target_definition_hash and base_definition_hash != target_definition_hash:
        checks.append(
            DataQualityCheck(
                code="caliber_changed",
                category="caliber_definition",
                status="fail",
                blocking=True,
                issue_category="comparability_conflict",
                message="两期使用的指标计算口径指纹不一致，暂不可比，请双版对照或按同一口径重算。",
                details={
                    "base_definition_hash": base_definition_hash,
                    "target_definition_hash": target_definition_hash,
                },
            )
        )
    else:
        checks.append(
            DataQualityCheck(
                code="caliber_consistent",
                category="caliber_definition",
                status="pass",
                blocking=False,
                issue_category="ok",
                message="两期使用同一指标口径版本。",
            )
        )

    b_start, b_end = _parse_period_span(base_period, grain)
    t_start, t_end = _parse_period_span(target_period, grain)

    cutoff: date | None = None
    if as_of_date is not None:
        cutoff = as_of_date if isinstance(as_of_date, date) else date.fromisoformat(str(as_of_date)[:10])

    if cutoff is not None:
        for label, p_str, p_end in (("基期", base_period, b_end), ("目标期", target_period, t_end)):
            if p_end is not None and p_end >= cutoff:
                checks.append(
                    DataQualityCheck(
                        code="unsettled_period",
                        category="completeness",
                        status="fail",
                        blocking=True,
                        issue_category="insufficient_data",
                        period=p_str,
                        message=f"{label}（{p_str}）尚未过完或未达结算水位（当前基准日 {cutoff.isoformat()}），禁止归因。",
                        details={"period_end": p_end.isoformat(), "as_of_date": cutoff.isoformat()},
                    )
                )

    for label, p_str, p_end, max_d_raw in (
        ("基期", base_period, b_end, base_data_max_date),
        ("目标期", target_period, t_end, target_data_max_date),
    ):
        if p_end is not None and max_d_raw is not None:
            max_d = max_d_raw if isinstance(max_d_raw, date) else date.fromisoformat(str(max_d_raw)[:10])
            if max_d < p_end:
                checks.append(
                    DataQualityCheck(
                        code="incomplete_period",
                        category="completeness",
                        status="fail",
                        blocking=True,
                        issue_category="insufficient_data",
                        period=p_str,
                        message=f"{label}（{p_str}）底表最新数据仅到 {max_d.isoformat()}，早于期末 {p_end.isoformat()}，数据不完整。",
                        details={"data_max_date": max_d.isoformat(), "period_end": p_end.isoformat()},
                    )
                )

    if b_start and b_end and t_start and t_end:
        b_days = (b_end - b_start).days + 1
        t_days = (t_end - t_start).days + 1
        if b_days != t_days and grain == "day":
            checks.append(
                DataQualityCheck(
                    code="window_length_mismatch",
                    category="comparability",
                    status="fail",
                    blocking=True,
                    issue_category="comparability_conflict",
                    message=f"两期统计窗口天数不一致（基期 {b_days} 天 vs 本期 {t_days} 天）。",
                )
            )
        elif grain == "day" and b_days == 1 and t_days == 1:
            b_is_wknd = b_start.weekday() >= 5
            t_is_wknd = t_start.weekday() >= 5
            if b_is_wknd != t_is_wknd:
                checks.append(
                    DataQualityCheck(
                        code="weekday_type_mismatch",
                        category="comparability",
                        status="warn",
                        blocking=False,
                        issue_category="unverified_warning",
                        message=(
                            f"两期星期类型不同（基期 {base_period} 为{'周末' if b_is_wknd else '工作日'}，"
                            f"目标期 {target_period} 为{'周末' if t_is_wknd else '工作日'}），建议优先采用同星期对比。"
                        ),
                    )
                )

    if calendar_tags:
        def category(label: str | None) -> str:
            value = (label or "").strip().casefold()
            if value in {"", "workday", "production", "工作日"} or value.startswith("正常"):
                return "normal"
            return value

        b_tag = category(calendar_tags.get(base_period))
        t_tag = category(calendar_tags.get(target_period))
        if b_tag != t_tag:
            checks.append(
                DataQualityCheck(
                    code="calendar_incomparable",
                    category="comparability",
                    status="fail",
                    blocking=True,
                    issue_category="comparability_conflict",
                    message=f"两期运营日历属性不同（基期「{b_tag}」vs 目标期「{t_tag}」），不可直接归因。",
                    details={"base_calendar": b_tag, "target_calendar": t_tag},
                )
            )

    return checks
