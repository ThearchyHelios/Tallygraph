"""Check Sheet Builder & Centralized Restricted-User Redaction (`check_sheet.py`).

Pure, domain-agnostic presentation & security layer built directly on top of
`ReconciliationReport` and `execute_metric_diagnosis` outputs.

Responsibilities:
1. Build a structured, self-auditable `check_sheet` for every check/diagnosis run:
   - Main metric value (2dp display + 4dp raw), optional external reference, independent
     numerator/denominator recomputation, exact diffs, unit, rounding rule, tolerance, calendar tag,
     per-period & overall trust status, explicit `observation_only` boundary notice, and actionable
     failure reasons.
   - Explicitly states factor-vs-dimension perspective separation (non-additive across perspectives).
2. Centralize `sanitize_report_for_restricted` across ALL five user-facing surfaces
   (Check/Detail, Evidence Drawer, Follow-Up Q&A, Re-Evaluation, Weekly Report) so restricted
   business users (`role="user"`) NEVER see raw SQL, SQL templates, physical table names, datasource
   IDs, query snapshots, or unauthorized underlying details.
"""
from __future__ import annotations

from app.semantics.evidence import assess

from collections.abc import Mapping
import copy
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from app.monitoring.quality import (
    PeriodCalculation,
    ReconciliationReport,
    _to_decimal,
    parse_numeric_reference,
    parse_tolerance_pp,
)

_NEXT_ACTION_BY_CODE: dict[str, str] = {
    "no_data": "请核查该统计期与对象范围内原始数据是否尚未入库，或放宽对象范围重试。",
    "unsettled_period": "当前统计期尚未结算完整，请待数据结算完成后重新检查，或选择已结算历史期。",
    "incomplete_period": "当前统计期缺少应有的明细，请核查记录是否完整或延迟到达。",
    "zero_denominator": "分母为 0，请核对原始记录与计算规则。该期无法计算比率。",
    "reconciliation_mismatch": "主指标结果与外部参考或独立复算超差，请返回业务建模核对公式与字段映射。",
    "dual_run_mismatch": "主指标与对照指标存在超差，请核查两套口径的过滤条件与统计粒度。",
    "duplicate_grain_rows": "同一业务对象同统计期存在重复明细行，请核查源表去重键或拆分规则。",
    "conflicting_grain_capacity": "同一对象的重复记录中，约定只计一次的分母数值不一致，请核对来源与汇总层级。",
    "verified_row_multiplied_period_cap": "请核实同一对象多条明细的计量方式，检查按统计期折算时有无重复计入。",
    "verified_cross_period_loss_contamination": "扣减项缺少统计日期约束，请核查各期范围并补充过滤条件。",
    "join_fanout_detected": "多表关联引发明细行膨胀，请先在子查询按统计粒度聚合再关联。",
    "physical_out_of_bounds": "计算结果超出指标约定的取值范围，请核对业务定义、计算公式与原始数据。",
    "caliber_changed": "对比两期口径定义指纹已发生变化，请改用相同版本口径重新计算或通过重评对比。",
    "calendar_incomparable": "请核对两期的运营日历标记，选择可以比较的期间后重试。",
    "same_period": "基期与目标期相同，请选择两个不同统计期进行对比。",
    "missing_numerator_or_denominator": "分子或分母为空值，无法完成比率复算，请核查明细数据完整性。",
    "missing_master_data": "关联主数据缺失必要字段，请补全主数据映射后重试。",
    "missing_loss_scope": "扣减明细缺少对应对象归属键，无法安全按对象扣减。",
    "blocked_by_unverified_trust": "当前策略要求独立核验通过（require_verified_trust=true），请提供外部参考或配置独立复算口径。",
    "unrecoverable_verification_context": "原封存报告未保留可重放的独立复算规则快照，按原规则重评无法恢复历史核验条件；请显式选择「按当前已发布规则重评」或重新提交完整复算规则。",
}

_SENSITIVE_TECH_KEYS = frozenset({
    "sql",
    "sql_template",
    "sql_template_preview",
    "sql_expression",
    "filter_sql",
    "table_name",
    "date_column",
    "answer_scope_ref",
    "fact_table",
    "deduction_table",
    "master_table",
    "factor_lookup_table",
    "datasource",
    "source_id",
    "source_name",
    "datasource_id",
    "event_binding_name",
    "channel_key",
    "query_snapshots",
    "queries",
    "raw_sql",
    "sql_reports",
    "sample_sql",
    "numerator_sql",
    "denominator_sql",
    "deduction_amount_sql",
    "valid_filter_sql",
})


def _r2_float(val: Decimal | float | int | str | None) -> float | None:
    d = _to_decimal(val)
    if d is None:
        return None
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _r4_float(val: Decimal | float | int | str | None) -> float | None:
    d = _to_decimal(val)
    if d is None:
        return None
    return float(d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _period_row(
    *,
    role: str,
    period: str,
    calc: PeriodCalculation | None,
    fallback_val: float | None,
    expected_raw: Any,
    unit: str,
    tolerance_dec: Decimal,
    period_blockers: list[Any],
    calendar_tag: str | None,
    independently_verified: bool,
) -> dict[str, Any]:
    primary_dec = calc.value if (calc is not None and calc.value is not None) else _to_decimal(fallback_val)
    indep_dec = calc.independent_value if calc is not None else None
    if calc is not None and calc.expected_value is not None:
        exp_dec = calc.expected_value
    else:
        try:
            exp_dec = parse_numeric_reference(expected_raw, unit=unit, field=f"expected_values[{period}]")
        except ValueError:
            exp_dec = None
    if calc is not None and calc.diff_from_expected_pp is not None:
        diff_ref_dec: Decimal | None = calc.diff_from_expected_pp
    elif primary_dec is not None and exp_dec is not None:
        diff_ref_dec = primary_dec - exp_dec
    else:
        diff_ref_dec = None

    if calc is not None and calc.diff_from_independent_pp is not None:
        diff_ind_dec: Decimal | None = calc.diff_from_independent_pp
    elif primary_dec is not None and indep_dec is not None:
        diff_ind_dec = primary_dec - indep_dec
    else:
        diff_ind_dec = None

    within_tol: bool | None = None
    tol_checks: list[bool] = []
    if diff_ref_dec is not None:
        tol_checks.append(abs(diff_ref_dec) <= tolerance_dec)
    if diff_ind_dec is not None:
        tol_checks.append(abs(diff_ind_dec) <= tolerance_dec)
    if tol_checks:
        within_tol = all(tol_checks)

    blocker_codes = {str(getattr(b, "code", "") or "") for b in period_blockers}
    failure_msgs = [str(getattr(b, "message", "") or "") for b in period_blockers if getattr(b, "message", None)]

    if "zero_denominator" in blocker_codes or (
        calc is not None and calc.denominator is not None and calc.denominator == 0
    ):
        p_status = "zero_denominator"
    elif "no_data" in blocker_codes or primary_dec is None:
        p_status = "missing_data"
    elif period_blockers or within_tol is False:
        p_status = "failed"
    elif exp_dec is not None or indep_dec is not None or independently_verified:
        p_status = "verified"
    else:
        p_status = "observation_only"

    return {
        "role": role,
        "period": period,
        "calendar_tag": calendar_tag or None,
        "primary_value": _r2_float(primary_dec),
        "primary_value_raw": _r4_float(primary_dec),
        "external_reference": _r2_float(exp_dec),
        "external_reference_raw": _r4_float(exp_dec),
        "independent_value": _r2_float(indep_dec),
        "independent_value_raw": _r4_float(indep_dec),
        "gross_numerator": _r2_float(calc.gross_numerator) if calc is not None else None,
        "numerator": _r2_float(calc.numerator) if calc is not None else None,
        "denominator": _r2_float(calc.denominator) if calc is not None else None,
        "deduction": _r2_float(calc.deduction) if calc is not None else None,
        "row_count": calc.row_count if calc is not None else None,
        "observed_sub_grains": list(calc.observed_sub_grains) if calc is not None else [],
        "diff_vs_reference": _r2_float(diff_ref_dec),
        "diff_vs_reference_raw": _r4_float(diff_ref_dec),
        "diff_vs_independent": _r2_float(diff_ind_dec),
        "diff_vs_independent_raw": _r4_float(diff_ind_dec),
        "within_tolerance": within_tol,
        "status": p_status,
        "failure_reasons": failure_msgs,
    }


def build_diagnosis_check_sheet(
    *,
    metric: Any,
    reconciliation: ReconciliationReport | None,
    base_period: str,
    target_period: str,
    base_value: float | None = None,
    target_value: float | None = None,
    tolerance_pp: Decimal | float | str = Decimal("0.01"),
    expected_values: Mapping[str, Any] | None = None,
    expected_source: str = "",
    scope: Mapping[str, Any] | None = None,
    scope_label: str = "",
    calendar_tags: Mapping[str, str] | None = None,
    blocked_by_trust: bool = False,
    reconcile_spec_source: str = "none",
    unrecoverable_verification_note: str | None = None,
) -> dict[str, Any]:
    """Build a canonical check sheet directly from reconciliation & metric calculation."""
    unit = str(getattr(metric, "unit", "") or "")
    delta_unit = "个百分点" if "%" in unit else unit
    try:
        tol_dec = parse_tolerance_pp(tolerance_pp, default=Decimal("0.01"))
    except ValueError:
        tol_dec = Decimal("0.01")
    tol_f = float(tol_dec)

    exp_map = dict(expected_values or {})
    cal_map = dict(calendar_tags or {})
    b_exp = exp_map.get("base", exp_map.get(base_period))
    t_exp = exp_map.get("target", exp_map.get(target_period))

    def _safe_parse_ref(rv: Any) -> Decimal | None:
        try:
            return parse_numeric_reference(rv, unit=unit)
        except ValueError:
            return None

    has_ext_ref = (_safe_parse_ref(b_exp) is not None) or (_safe_parse_ref(t_exp) is not None)

    blockers = list(reconciliation.blockers) if reconciliation is not None else []
    warnings = list(reconciliation.warnings) if reconciliation is not None else []
    trust_level = reconciliation.trust_level if reconciliation is not None else "unverified_observational"
    indep_verified = bool(reconciliation.independently_verified) if reconciliation is not None else False
    blocks_attr = bool(reconciliation.blocks_attribution) if reconciliation is not None else False

    b_blockers = [b for b in blockers if b.period in (base_period, "base", None, "")]
    t_blockers = [b for b in blockers if b.period in (target_period, "target", None, "")]

    base_row = _period_row(
        role="base",
        period=base_period,
        calc=reconciliation.base if reconciliation is not None else None,
        fallback_val=base_value,
        expected_raw=b_exp,
        unit=unit,
        tolerance_dec=tol_dec,
        period_blockers=b_blockers,
        calendar_tag=cal_map.get(base_period),
        independently_verified=indep_verified,
    )
    target_row = _period_row(
        role="target",
        period=target_period,
        calc=reconciliation.target if reconciliation is not None else None,
        fallback_val=target_value,
        expected_raw=t_exp,
        unit=unit,
        tolerance_dec=tol_dec,
        period_blockers=t_blockers,
        calendar_tag=cal_map.get(target_period),
        independently_verified=indep_verified,
    )

    has_indep_calc = (
        base_row["independent_value"] is not None or target_row["independent_value"] is not None
    )

    failure_reasons: list[dict[str, Any]] = []
    for b in blockers:
        code = str(b.code or "quality_blocker")
        failure_reasons.append({
            "code": code,
            "period": b.period,
            "category": b.resolved_issue_category,
            "message": str(b.message or ""),
            "next_action": _NEXT_ACTION_BY_CODE.get(code, "请核查源数据与口径定义后重新执行检查。"),
        })
    if blocked_by_trust and not blocks_attr:
        failure_reasons.append({
            "code": "blocked_by_unverified_trust",
            "period": None,
            "category": "unverified_warning",
            "message": "当前检查要求独立核验通过。由于没有外部参考且缺少独立复算依据，已暂停归因。",
            "next_action": _NEXT_ACTION_BY_CODE["blocked_by_unverified_trust"],
        })
    if unrecoverable_verification_note:
        failure_reasons.append({
            "code": "unrecoverable_verification_context",
            "period": None,
            "category": "unverified_warning",
            "message": unrecoverable_verification_note,
            "next_action": _NEXT_ACTION_BY_CODE["unrecoverable_verification_context"],
        })

    warning_items = [
        {
            "code": str(w.code or "warning"),
            "period": w.period,
            "category": w.resolved_issue_category,
            "message": str(w.message or ""),
        }
        for w in warnings
    ]

    if blocks_attr or blocked_by_trust or bool(unrecoverable_verification_note):
        if trust_level == "blocked_insufficient_data" or any(
            r["category"] == "insufficient_data" for r in failure_reasons
        ):
            sheet_status = "insufficient_data"
        else:
            sheet_status = "blocked_failed"
        verif_basis = "blocked"
        observation_only = False
    elif indep_verified and trust_level == "verified_trusted":
        sheet_status = "verified"
        if has_ext_ref and has_indep_calc:
            verif_basis = "external_reference_and_independent"
        elif has_ext_ref:
            verif_basis = "external_reference"
        else:
            verif_basis = "independent_recomputation"
        observation_only = False
    else:
        sheet_status = "observation_only"
        verif_basis = "observation_only"
        observation_only = True

    observation_boundary_note: str | None = None
    if observation_only:
        observation_boundary_note = (
            "观测级分析边界：当前未提供外部参考值且独立复算尚未通过，仅可用于观测（observation_only）。"
            "仅用于趋势观察与初步排查，不得直接作为正式告警或经营结算依据。如需升级为已核验口径，请补充外部参考答案或完善业务建模独立复算规则。"
        )
    elif sheet_status == "verified" and not has_ext_ref:
        observation_boundary_note = (
            "本次已通过独立复算核验。需要对照外部报表时，可填写参考值一并比对。"
        )

    b_v = base_row["primary_value_raw"]
    t_v = target_row["primary_value_raw"]
    delta_raw = _r4_float(Decimal(str(t_v)) - Decimal(str(b_v))) if (b_v is not None and t_v is not None) else None
    delta_disp = _r2_float(delta_raw)
    if delta_raw is None:
        direction = "unknown"
    elif abs(delta_raw) <= 1e-9:
        direction = "flat"
    elif delta_raw < 0:
        direction = "down"
    else:
        direction = "up"

    decision = assess("diagnosis", calculated=delta_raw is not None, traceable=bool(has_ext_ref or has_indep_calc),
                      independent=sheet_status == "verified", blocked=sheet_status == "blocked_failed",
                      complete=sheet_status != "insufficient_data")
    return {
        "assessment": decision,
        "status": sheet_status,
        "verification_basis": verif_basis,
        "trust_level": trust_level,
        "independently_verified": indep_verified,
        "observation_only": observation_only,
        "observation_boundary_note": observation_boundary_note,
        "attribution_allowed": not (blocks_attr or blocked_by_trust or bool(unrecoverable_verification_note)),
        "reconcile_spec_source": reconcile_spec_source,
        "metric_key": str(getattr(metric, "key", "") or ""),
        "metric_name": str(getattr(metric, "name", "") or ""),
        "scope": dict(scope or {}),
        "scope_label": scope_label or "全量口径",
        "unit": unit,
        "delta_unit": delta_unit,
        "rounding": {
            "mode": "ROUND_HALF_UP",
            "decimals": 2,
            "label": "四舍五入保留 2 位小数（底层差值按 4 位小数校验容差）",
        },
        "tolerance": tol_f,
        "tolerance_label": f"±{tol_f:.2f} {delta_unit}".strip(),
        "external_reference_provided": has_ext_ref,
        "external_reference_source": str(expected_source or ("人工填写外部参考" if has_ext_ref else "")),
        "comparability_verdict": reconciliation.comparability_verdict if reconciliation is not None else "unknown",
        "period_delta": {
            "base_period": base_period,
            "target_period": target_period,
            "base_value": base_row["primary_value"],
            "target_value": target_row["primary_value"],
            "delta": delta_disp,
            "delta_raw": delta_raw,
            "delta_unit": delta_unit,
            "direction": direction,
        },
        "periods": [base_row, target_row],
        "failure_reasons": failure_reasons,
        "warnings": warning_items,
        "perspectives_separation_note": (
            "构成因子拆解与业务维度下钻属于彼此独立的分析视角，"
            "严禁将因子贡献与维度贡献、或不同维度切面之间的贡献直接相加。"
        ),
    }


def _collect_physical_names(obj: Any, out: set[str]) -> None:
    """Collect physical table / datasource names from structured keys before stripping, for prose defense-in-depth."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            ks = str(k)
            if ks in (
                "table_name",
                "date_column",
                "fact_table",
                "deduction_table",
                "master_table",
                "factor_lookup_table",
                "event_binding_name",
                "source_name",
                "datasource",
            ) and isinstance(v, str) and len(v.strip()) >= 3:
                out.add(v.strip())
            else:
                _collect_physical_names(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_physical_names(item, out)


def _scrub_prose_tokens(text: str, physical_names: set[str]) -> str:
    if not text or not physical_names:
        return text
    cleaned = text
    for pname in sorted(physical_names, key=len, reverse=True):
        cleaned = cleaned.replace(f"（{pname}）", "").replace(f"({pname})", "")
        cleaned = cleaned.replace(f"`{pname}`", "受控业务表")
    return cleaned


def _strip_sensitive_recursive(obj: Any, physical_names: set[str] | None = None) -> Any:
    """Recursively strip SQL, physical table names, datasource identifiers, and raw query dumps."""
    if isinstance(obj, Mapping):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks in _SENSITIVE_TECH_KEYS:
                continue
            if ks == "applied_event_policy" and isinstance(v, Mapping):
                clean[ks] = {
                    "redacted": True,
                    "binding_count": len(v),
                    "note": "当前以受限业务角色查看，底层物理事件表与过滤条件已按权限脱敏。",
                }
                continue
            if ks == "channel_label" and isinstance(v, str) and "." in v:
                # Replace physical `table.col` with business-neutral channel label for restricted users
                clean[ks] = "受控业务事件通道"
                continue
            if ks in ("note", "claim", "message", "summary_markdown", "narrative_markdown", "inclusion_reason") and isinstance(v, str) and physical_names:
                clean[ks] = _scrub_prose_tokens(v, physical_names)
                continue
            clean[ks] = _strip_sensitive_recursive(v, physical_names)
        return clean
    if isinstance(obj, list):
        return [_strip_sensitive_recursive(x, physical_names) for x in obj]
    return obj


def sanitize_report_for_restricted(report: dict[str, Any]) -> dict[str, Any]:
    """Strip internal SQL fragments, physical table/source identifiers, and raw query dumps for restricted users."""
    if not isinstance(report, Mapping):
        return report
    physical_names: set[str] = set()
    _collect_physical_names(report, physical_names)
    out = copy.deepcopy(dict(report))
    out["restricted"] = True
    for key in ("fact_bundle", "report_artifact", "ai_narrative_structured", "governed_markdown",
                "historical_review_references", "presentation_hash"):
        out.pop(key, None)
    for key in ("verified_claims", "field_review", "limitations", "investigation"):
        if out.get(key):
            out[key] = _strip_sensitive_recursive(out[key], physical_names)

    for txt_k in ("narrative_markdown", "summary_markdown", "answer"):
        if isinstance(out.get(txt_k), str) and physical_names:
            out[txt_k] = _scrub_prose_tokens(out[txt_k], physical_names)

    if isinstance(out.get("reconciliation"), dict):
        out["reconciliation"] = _strip_sensitive_recursive(out["reconciliation"], physical_names)

    if isinstance(out.get("check_sheet"), dict):
        out["check_sheet"] = _strip_sensitive_recursive(out["check_sheet"], physical_names)

    if isinstance(out.get("verification_context"), dict):
        vc = dict(out["verification_context"])
        if vc.get("reconcile_spec") is not None:
            vc["reconcile_spec"] = {"redacted": True}
        out["verification_context"] = _strip_sensitive_recursive(vc, physical_names)

    if isinstance(out.get("applied_event_policy"), dict):
        # Hide physical event table/source mappings & SQL predicates from restricted business users
        out["applied_event_policy"] = {
            "redacted": True,
            "binding_count": len(out["applied_event_policy"]),
            "note": "当前以受限业务角色查看，底层物理事件表与过滤条件已按权限脱敏。",
        }

    if isinstance(out.get("attribution_tree"), dict):
        at = dict(out["attribution_tree"])
        for drop_k in ("datasource", "source_id", "source_name", "queries", "query_snapshots", "raw_sql", "sql_reports"):
            at.pop(drop_k, None)
        if isinstance(at.get("summary_markdown"), str) and physical_names:
            at["summary_markdown"] = _scrub_prose_tokens(at["summary_markdown"], physical_names)
        if isinstance(at.get("stages"), dict):
            at["stages"] = _strip_sensitive_recursive(at["stages"], physical_names)
        if isinstance(at.get("evidence"), list):
            at["evidence"] = _strip_sensitive_recursive(at["evidence"], physical_names)
        # The nested tree also contains duplicate raw conclusions and sample rows.
        out["attribution_tree"] = _strip_sensitive_recursive(at, physical_names)

    if isinstance(out.get("dimension_breakdowns"), list):
        out["dimension_breakdowns"] = _strip_sensitive_recursive(out["dimension_breakdowns"], physical_names)

    if isinstance(out.get("factor_decomposition"), dict):
        out["factor_decomposition"] = _strip_sensitive_recursive(out["factor_decomposition"], physical_names)

    if isinstance(out.get("conclusions"), dict):
        out["conclusions"] = _strip_sensitive_recursive(out["conclusions"], physical_names)

    if isinstance(out.get("fact_card"), dict):
        out["fact_card"] = _strip_sensitive_recursive(out["fact_card"], physical_names)

    if isinstance(out.get("reevaluation_audit"), dict):
        out["reevaluation_audit"] = _strip_sensitive_recursive(out["reevaluation_audit"], physical_names)

    # For follow-up Q&A payloads (`frozen_evidence`, `live_exploration`)
    if isinstance(out.get("frozen_evidence"), list):
        out["frozen_evidence"] = _strip_sensitive_recursive(out["frozen_evidence"], physical_names)
    if isinstance(out.get("live_exploration"), list):
        out["live_exploration"] = _strip_sensitive_recursive(out["live_exploration"], physical_names)

    return out
