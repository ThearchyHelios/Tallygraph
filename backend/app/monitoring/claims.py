"""Four-tier epistemic conclusion builder, 5-field Fact Card & Claim Guard.

Strictly separates:
1. `verified_facts` (已验证的计算事实)
2. `quantified_contributions` (已量化的变化贡献)
3. `evidenced_associations` (有证据支持的关联原因 — never stated as causal proof!)
4. `pending_verification` (尚待现场核实的原因)
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any, Literal

from app.db.models_metrics import SemanticMetric
from app.monitoring.quality import (
    ReconciliationReport,
    merge_time_intervals,
    snapshot_metric_definition,
)

# Forbidden deterministic causal claims for non-field-confirmed associations
_CAUSAL_OVERCLAIM_PATTERNS = (
    re.compile(r"(?:根本原因|确认为|已证实(?:根本)?原因|因果证明|直接证明(?:是|由)|必然导致|确定由.+?(?:导致|引起))"),
    re.compile(r"\b(?:proven root cause|definitively caused by|causal proof)\b", re.IGNORECASE),
)
_RISE_WORDS_RE = re.compile(r"(?:上升|增长|提高|上涨|扩大提升|增加\s*\d)")
_DROP_WORDS_RE = re.compile(r"(?:下降|下跌|下滑|降低|暴跌|回落|减少\s*\d)")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_EVIDENCE_REF_RE = re.compile(r"\b([QA]\d+)\b")
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])([+-]?\d+(?:\.\d+)?)\s*(%|个百分点|pp|倍|x|分钟|小时|单|条|个)?")
_CLOSURE_CLAIM_RE = re.compile(r"(?:闭合验证通过|贡献完全闭合|完全闭合|100%\s*闭合)")
_CROSS_DIM_SUM_RE = re.compile(r"(?:(?:班次|维度|承运商|产线).{0,12}(?:与|和|加).{0,12}(?:维度|班次|产线|因子).{0,12}(?:合计|相加|总计))")


def _r2(val: float | Decimal | None) -> float | None:
    if val is None:
        return None
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return float(d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _r4(val: float | Decimal | None) -> float | None:
    if val is None:
        return None
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    return float(d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _sign_dir(delta: float | Decimal | None) -> Literal["up", "down", "flat"] | None:
    if delta is None:
        return None
    v = float(delta)
    if abs(v) <= 1e-9:
        return "flat"
    return "up" if v > 0 else "down"


def collect_allowed_ground_truth_numbers(
    *,
    base_value: float | None = None,
    target_value: float | None = None,
    delta: float | None = None,
    pct_change: float | None = None,
    factor_decomp: Mapping[str, Any] | None = None,
    dimension_breakdowns: Sequence[Mapping[str, Any]] = (),
    conclusions: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    investigation: Mapping[str, Any] | None = None,
    reconciliation: ReconciliationReport | Mapping[str, Any] | None = None,
) -> list[float]:
    """Collect every deterministically computed business number that an AI narrative is permitted to cite."""
    nums: list[float] = []

    def _add(v: Any) -> None:
        if v is None or isinstance(v, bool):
            return
        try:
            f = float(v)
        except (TypeError, ValueError):
            return
        nums.append(f)
        nums.append(abs(f))

    for v in (base_value, target_value, delta, pct_change):
        _add(v)
    if base_value is not None and target_value is not None and abs(base_value) > 1e-12:
        _add((target_value - base_value) * 100.0 / abs(base_value))

    if reconciliation is not None:
        rec_d = reconciliation.to_dict() if hasattr(reconciliation, "to_dict") else dict(reconciliation)
        for side_k in ("base", "target"):
            sd = rec_d.get(side_k)
            if isinstance(sd, Mapping):
                for fk in ("value", "gross_numerator", "numerator", "denominator", "deduction", "independent_value"):
                    _add(sd.get(fk))

    if factor_decomp:
        _add(factor_decomp.get("residual"))
        for f in factor_decomp.get("factors") or []:
            for k in ("base_value", "target_value", "delta", "contribution", "contribution_display", "share"):
                _add(f.get(k))
            if f.get("share") is not None:
                _add(float(f["share"]) * 100.0)
        for off in factor_decomp.get("offset_items") or []:
            _add(off.get("contribution"))
            _add(off.get("contribution_display"))

    for bd in dimension_breakdowns or ():
        for item in bd.get("top_items") or []:
            for k in (
                "base_value", "target_value", "own_delta", "own_delta_display",
                "base_numerator", "target_numerator", "base_denominator", "target_denominator",
                "contribution", "contribution_display", "share",
            ):
                _add(item.get(k))
            if item.get("share") is not None:
                _add(float(item["share"]) * 100.0)
        unalloc = bd.get("unallocated_deduction")
        if isinstance(unalloc, Mapping):
            for k in ("base_deduction", "target_deduction", "base_rate_pp", "target_rate_pp", "contribution", "contribution_display"):
                _add(unalloc.get(k))
        oth = bd.get("others")
        if isinstance(oth, Mapping):
            for k in ("count", "contribution", "contribution_display"):
                _add(oth.get(k))

    if conclusions:
        for item in conclusions.get("evidenced_associations") or []:
            for k in ("hop", "anom_hit_entities", "anom_cohort_size", "ctrl_hit_entities", "ctrl_cohort_size", "lag_periods"):
                _add(item.get(k))
            if item.get("lift") is not None and int(item.get("ctrl_cohort_size") or 0) > 0 and int(item.get("ctrl_hit_entities") or 0) > 0:
                _add(item.get("lift"))
            shb = item.get("self_history_basis")
            if isinstance(shb, Mapping):
                _add(shb.get("hit_periods"))
                _add(shb.get("total_periods"))
                if shb.get("hist_rate") is not None:
                    _add(float(shb["hist_rate"]) * 100.0)
            for sr in item.get("sample_rows") or []:
                if isinstance(sr, Mapping):
                    for sv in sr.values():
                        if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                            _add(sv)
                        elif isinstance(sv, str):
                            for nm in _NUMBER_TOKEN_RE.finditer(_ISO_DATE_RE.sub(" ", sv)):
                                _add(nm.group(1))
        for item in conclusions.get("pending_verification") or []:
            for k in ("pages_fetched", "groups_scanned", "rows_scanned", "unparseable_count", "ambiguous_timezone_count"):
                _add(item.get(k))
        for item in conclusions.get("verified_facts") or []:
            for k in (
                "metric_version", "base_value", "target_value", "delta",
                "base_gross_numerator", "target_gross_numerator",
                "base_deduction", "target_deduction",
                "base_net_numerator", "target_net_numerator",
                "base_denominator", "target_denominator",
            ):
                _add(item.get(k))

    if investigation:
        _add(investigation.get("queries_used"))
        _add(investigation.get("depth_used"))
        _add(investigation.get("llm_calls_used"))
        _add(investigation.get("unexplained_residual"))
        if investigation.get("explained_share") is not None:
            _add(float(investigation["explained_share"]) * 100.0)

    return nums


def validate_narrative_claims(
    narrative: str,
    *,
    metric_name: str,
    delta: float | None,
    has_field_confirmed_cause: bool = False,
    metric_key: str | None = None,
    unit: str = "",
    pct_change: float | None = None,
    allowed_numbers: Sequence[float] | None = None,
    allowed_periods: Sequence[str] | None = None,
    allowed_evidence_refs: Sequence[str] | None = None,
    closure_verified: bool | None = None,
    require_metric_name: bool = False,
) -> list[dict[str, str]]:
    """Deterministic anti-hallucination, numeric-fidelity & anti-causal-overclaim validator."""
    text = str(narrative or "").strip()
    violations: list[dict[str, str]] = []
    if not text:
        violations.append({"code": "empty_narrative", "message": "生成的分析摘要为空。"})
        return violations

    # 1. Metric name presence (when required for AI narratives)
    if require_metric_name:
        m_names = [n for n in (metric_name, metric_key) if n]
        if m_names and not any(n.lower() in text.lower() for n in m_names):
            violations.append(
                {
                    "code": "missing_metric_name",
                    "message": f"AI 摘要未明确提及目标指标名称「{metric_name}」。",
                }
            )

    # 2. Direction consistency
    if delta is not None:
        if delta < -1e-9 and _RISE_WORDS_RE.search(text) and not _DROP_WORDS_RE.search(text):
            violations.append(
                {
                    "code": "direction_contradiction",
                    "message": f"指标「{metric_name}」实际变化为负（{delta:.2f}），摘要却表述为上升/增长。",
                }
            )
        elif delta > 1e-9 and _DROP_WORDS_RE.search(text) and not _RISE_WORDS_RE.search(text):
            violations.append(
                {
                    "code": "direction_contradiction",
                    "message": f"指标「{metric_name}」实际变化为正（+{delta:.2f}），摘要却表述为下降/下跌。",
                }
            )

    # 3. Anti-causal overclaim
    if not has_field_confirmed_cause:
        for pat in _CAUSAL_OVERCLAIM_PATTERNS:
            m = pat.search(text)
            if m:
                violations.append(
                    {
                        "code": "causal_overclaim",
                        "message": f"禁止将统计关联或未现场核实的线索表述为确定因果关系（命中禁用表述：「{m.group(0)}」）。",
                    }
                )
                break

    # 4. Date / period grounding (never invent dates outside known periods)
    if allowed_periods is not None:
        allow_p = {str(p).strip()[:10] for p in allowed_periods if str(p).strip()}
        if allow_p:
            for m in _ISO_DATE_RE.finditer(text):
                cited_d = m.group(1)
                if cited_d not in allow_p:
                    violations.append(
                        {
                            "code": "period_mismatch",
                            "message": f"摘要引用了未在本次核验范围内的日期「{cited_d}」。",
                        }
                    )
                    break

    # 5. Evidence reference grounding (never invent [Q99] / [A99])
    if allowed_evidence_refs is not None:
        allow_refs = {str(r).strip() for r in allowed_evidence_refs if str(r).strip()}
        for m in _EVIDENCE_REF_RE.finditer(text):
            ref = m.group(1)
            if allow_refs and ref not in allow_refs:
                violations.append(
                    {
                        "code": "invalid_evidence_ref",
                        "message": f"摘要引用了不存在的证据编号「{ref}」。",
                    }
                )
                break

    # 6. Numeric fidelity & pp vs pct separation (strictly reject fabricated metrics!)
    if allowed_numbers is not None:
        # Strip ISO dates, evidence refs, version tags (v1/v2), and ordered list prefixes (`1. `, `2. `)
        scrubbed = _ISO_DATE_RE.sub(" ", text)
        scrubbed = re.sub(r"\b[QAvV]\d+\b", " ", scrubbed)
        scrubbed = re.sub(r"(?m)^\s*\d+[\.\)、]\s*", " ", scrubbed)
        scrubbed = re.sub(r"第\s*\d+\s*(?:跳|步|轮|期|项|名)", " ", scrubbed)
        scrubbed = re.sub(r"Top\s*\d+", " ", scrubbed, flags=re.IGNORECASE)
        scrubbed = re.sub(r"\b[A-Za-z]{1,6}[-_]?\d{1,4}\b", " ", scrubbed)  # Object codes like L01, F01, WH01
        gt = [float(x) for x in allowed_numbers]
        for m in _NUMBER_TOKEN_RE.finditer(scrubbed):
            raw_num = m.group(1)
            unit_tok = (m.group(2) or "").strip()
            # Only audit numbers accompanied by business units OR decimals (avoid flagging benign prose counts like "两/2项")
            if not unit_tok and "." not in raw_num and abs(float(raw_num)) < 5:
                continue
            val = float(raw_num)
            # Check pp vs pct conflation explicitly for percentage metrics
            if (
                "%" in str(unit or "")
                and unit_tok in ("个百分点", "pp")
                and delta is not None
                and pct_change is not None
                and abs(abs(pct_change) - abs(delta)) >= 0.5
                and abs(abs(val) - abs(pct_change)) <= 0.15
                and abs(abs(val) - abs(delta)) > 0.3
            ):
                violations.append(
                    {
                        "code": "pp_pct_confusion",
                        "message": f"摘要将相对百分比变化（{pct_change:.2f}%）误写为「{raw_num}{unit_tok}」（实际绝对差值为 {delta:.2f} 个百分点）。",
                    }
                )
                break
            if gt and not any(abs(val - g) <= max(0.06, abs(g) * 0.001) for g in gt):
                violations.append(
                    {
                        "code": "ungrounded_number",
                        "message": f"摘要出现未在确定性计算结果中出现的数值「{raw_num}{unit_tok}」，已判定为潜在数值编造并触发回退。",
                    }
                )
                break

    # 7. Closure consistency & cross-dimension non-additivity
    if closure_verified is False and _CLOSURE_CLAIM_RE.search(text):
        violations.append(
            {
                "code": "closure_contradiction",
                "message": "构成因子拆解未通过闭合校验，摘要禁止宣称贡献完全闭合。",
            }
        )
    if _CROSS_DIM_SUM_RE.search(text):
        violations.append(
            {
                "code": "cross_dimension_additive_error",
                "message": "禁止将存在重叠关系的多个业务维度贡献直接相加。",
            }
        )

    return violations


def normalize_event_enrichment(ev: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize enrichment lift safely for BOTH new reports and legacy sealed artifacts (zero fake 100x)."""
    n_anom = int(ev.get("anom_cohort_size") or 0)
    ka = int(ev.get("anom_hit_entities") or 0)
    n_ctrl = int(ev.get("ctrl_cohort_size") or 0)
    kc = int(ev.get("ctrl_hit_entities") or 0)
    raw_lift = ev.get("lift")
    self_hist = ev.get("self_history_basis") if isinstance(ev.get("self_history_basis"), Mapping) else None

    if n_ctrl <= 0:
        lift = None
        lift_status = "no_control_cohort"
        lift_note = "无有效对照组样本（0/0），无法计算空间富集倍数"
    elif kc <= 0:
        lift = None
        lift_status = "zero_control_hits"
        lift_note = f"对照组 {n_ctrl} 个对象中 0 个命中（分母为 0，不虚构倍数）"
    else:
        if raw_lift is not None:
            lift = round(float(raw_lift), 2)
        else:
            pa = ka / max(n_anom, 1)
            pc = kc / n_ctrl
            lift = round(pa / pc, 2)
        if n_anom < 2 or n_ctrl < 2:
            lift_status = "small_sample"
            lift_note = f"小样本参考倍数 {lift}x（异动组 {ka}/{n_anom}，对照组 {kc}/{n_ctrl}）"
        else:
            lift_status = "valid"
            lift_note = f"对照组命中 {kc}/{n_ctrl}（富集倍数 {lift}x）"

    hist_clause = ""
    if self_hist and self_hist.get("summary"):
        hist_clause = f"；依据：{self_hist['summary']}"

    return {
        "lift": lift,
        "lift_status": lift_status,
        "lift_note": lift_note,
        "self_history_basis": dict(self_hist) if self_hist else None,
        "claim_clause": f"异动组命中 {ka}/{n_anom}，{lift_note}{hist_clause}",
    }


_PROVENANCE_META_KEYS = frozenset({
    "full_object_scope",
    "full_object_label",
    "business_period",
    "event_timestamp",
    "local_timestamp",
    "detected_timestamp_kind",
    "applied_tz_basis",
    "timezone",
    "source_record_id",
    "trace_ref",
    "trace_degraded",
    "channel_key",
    "channel_label",
    "event_type_column",
    "event_window",
    "rule_version",
    "rule_source",
    "inclusion_reason",
    "require_onsite_confirmation",
})

_LOGISTICS_DOMAIN_TOKENS = (
    "warehouse", "carrier", "delivery", "fulfill", "sla", "shipment", "dispatch",
    "order_sla", "on_time", "logistics", "仓", "履约", "运单", "承运", "签收", "发运", "配送", "物流",
)
_MFG_DOMAIN_TOKENS = (
    "teep", "oee", "scrap", "equipment", "workshop", "foaming", "shift_code", "line_code",
    "产线", "班次", "报废", "设备", "发泡", "停机", "工厂", "车间",
)


def _infer_domain_wording(
    metric: SemanticMetric,
    tree: Mapping[str, Any] | None,
    dimension_breakdowns: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Select domain-appropriate or strictly neutral operational wording without hardcoding manufacturing copy."""
    parts: list[str] = [
        str(getattr(metric, "key", "") or ""),
        str(getattr(metric, "name", "") or ""),
        str(getattr(metric, "description", "") or ""),
    ]
    for d in getattr(metric, "dimensions", None) or []:
        if isinstance(d, Mapping):
            parts.append(str(d.get("key") or ""))
            parts.append(str(d.get("label") or ""))
            parts.append(str(d.get("entity_key") or ""))
    for bd in dimension_breakdowns or ():
        parts.append(str(bd.get("dimension_key") or ""))
        parts.append(str(bd.get("dimension_label") or ""))
    if isinstance(tree, Mapping):
        l2 = (tree.get("stages") or {}).get("l2_entities") or {}
        parts.append(str(l2.get("entity_key") or ""))
        parts.append(str(l2.get("entity_label") or ""))
        parts.append(str(tree.get("scope_label") or ""))
    hay = " ".join(parts).lower()

    if any(tok in hay for tok in _LOGISTICS_DOMAIN_TOKENS):
        return {
            "domain": "logistics",
            "no_event_parenthetical": "无记录不等于现场无发运延迟、运力波动或异常拦截",
            "no_event_action": "请结合仓库发运记录、承运商调度日志与异常运单核实变化原因。",
            "onsite_action": "请仓库/履约负责人核对原始运单与作业日志后记录人工复核意见。",
            "fallback_action": "请业务负责人核对原始运单与作业记录后补充复核结论。",
        }
    if any(tok in hay for tok in _MFG_DOMAIN_TOKENS):
        return {
            "domain": "manufacturing",
            "no_event_parenthetical": "无记录不等于现场无停机、排产调整或设备异常",
            "no_event_action": "请结合现场排产变更单、调班记录与设备维修工单核实变化原因。",
            "onsite_action": "请产线/计划负责人核对原始工单与排产单后记录人工复核意见。",
            "fallback_action": "请现场核对原始工单与生产记录确认原因。",
        }
    return {
        "domain": "general",
        "no_event_parenthetical": "无记录不等于现场无业务异常或人工调整",
        "no_event_action": "请结合原始业务单据、操作日志与变更记录核实变化原因。",
        "onsite_action": "请业务负责人核对原始业务记录后填写人工复核意见。",
        "fallback_action": "请核对原始业务单据与操作日志确认原因。",
    }


def _build_four_tier_conclusions(
    *,
    metric: SemanticMetric,
    reconciliation: ReconciliationReport | None,
    tree: Mapping[str, Any] | None,
    factor_decomp: Mapping[str, Any],
    dimension_breakdowns: Sequence[Mapping[str, Any]],
    l0_baseline_status: str,
    unauthorized_skipped: int,
    evidence_refs: Sequence[str],
    restricted: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    """Assemble the 4 mandatory epistemic buckets & 5-field Fact Card."""
    verified_facts: list[dict[str, Any]] = []
    quantified_contributions: list[dict[str, Any]] = []
    evidenced_associations: list[dict[str, Any]] = []
    pending_verification: list[dict[str, Any]] = []

    domain_copy = _infer_domain_wording(metric, tree, dimension_breakdowns)
    stages = (tree or {}).get("stages") or {}
    l0 = stages.get("l0_gate") or {}
    l3 = stages.get("l3_topology_events") or {}
    unit = str(getattr(metric, "unit", "") or "")
    delta_unit = "个百分点" if "%" in unit else unit

    if reconciliation is not None:
        b_period = reconciliation.base_period
        t_period = reconciliation.target_period
        b_val = float(reconciliation.base.value) if reconciliation.base.value is not None else None
        t_val = float(reconciliation.target.value) if reconciliation.target.value is not None else None
        delta_val = float(reconciliation.delta) if reconciliation.delta is not None else None
        def_ver = reconciliation.definition_snapshot.metric_version
        def_hash = reconciliation.definition_snapshot.definition_hash
    else:
        b_period = str(l0.get("base_period") or "")
        t_period = str(l0.get("target_period") or "")
        b_val = float(l0["base_value"]) if l0.get("base_value") is not None else None
        t_val = float(l0["target_value"]) if l0.get("target_value") is not None else None
        delta_val = float(l0["delta"]) if l0.get("delta") is not None else None
        def_ver = int(getattr(metric, "version", 1) or 1)
        def_hash = snapshot_metric_definition(metric).definition_hash

    direction = _sign_dir(delta_val)
    q0_refs = [r for r in evidence_refs[:2] if r]

    # --- Bucket 1: Verified Calculation Facts ---
    if b_val is not None and t_val is not None and delta_val is not None:
        dir_zh = "持平" if direction == "flat" else ("上升" if direction == "up" else "下降")
        delta_abs = abs(delta_val)
        verified_facts.append(
            {
                "kind": "metric_change",
                "metric_key": metric.key,
                "metric_name": metric.name,
                "metric_version": def_ver,
                "definition_hash": def_hash[:16],
                "base_period": b_period,
                "target_period": t_period,
                "base_value": _r2(b_val),
                "target_value": _r2(t_val),
                "delta": _r2(delta_val),
                "unit": unit,
                "delta_unit": delta_unit,
                "direction": direction,
                "claim": (
                    f"指标「{metric.name}」（口径 v{def_ver}）从 {b_period} 的 {b_val:.2f}{unit} "
                    f"变化至 {t_period} 的 {t_val:.2f}{unit}，"
                    + ("两期持平" if direction == "flat" else f"{dir_zh} {delta_abs:.2f} {delta_unit}")
                    + "。"
                ),
                "evidence_refs": q0_refs,
            }
        )

    reconciliation_numbers: dict[str, Any] | None = None
    if reconciliation is not None:
        if reconciliation.base.denominator is not None and reconciliation.target.denominator is not None:
            b_gross = float(reconciliation.base.gross_numerator) if reconciliation.base.gross_numerator is not None else (
                float(reconciliation.base.numerator + (reconciliation.base.deduction or Decimal("0")))
                if reconciliation.base.numerator is not None else None
            )
            t_gross = float(reconciliation.target.gross_numerator) if reconciliation.target.gross_numerator is not None else (
                float(reconciliation.target.numerator + (reconciliation.target.deduction or Decimal("0")))
                if reconciliation.target.numerator is not None else None
            )
            b_ded = float(reconciliation.base.deduction) if reconciliation.base.deduction is not None else None
            t_ded = float(reconciliation.target.deduction) if reconciliation.target.deduction is not None else None
            b_net = float(reconciliation.base.numerator) if reconciliation.base.numerator is not None else None
            t_net = float(reconciliation.target.numerator) if reconciliation.target.numerator is not None else None
            b_den = float(reconciliation.base.denominator)
            t_den = float(reconciliation.target.denominator)
            reconciliation_numbers = {
                "base_gross_numerator": _r2(b_gross),
                "target_gross_numerator": _r2(t_gross),
                "base_deduction": _r2(b_ded),
                "target_deduction": _r2(t_ded),
                "base_net_numerator": _r2(b_net),
                "target_net_numerator": _r2(t_net),
                "base_denominator": _r2(b_den),
                "target_denominator": _r2(t_den),
            }
            if b_ded is not None or t_ded is not None:
                nd_claim = (
                    f"分子分母独立复算明细：扣减前产出由 {b_gross:g} 变至 {t_gross:g}，"
                    f"两期扣减/报废项分别为 {(b_ded or 0):g} 与 {(t_ded or 0):g}"
                    f"（净分子 {b_net:g} → {t_net:g}），分母两期分别为 {b_den:g} 与 {t_den:g}。"
                )
            else:
                nd_claim = (
                    f"分子分母独立复算明细：分子由 {b_net:g} 变至 {t_net:g}，"
                    f"分母两期分别为 {b_den:g} 与 {t_den:g}。"
                )
            verified_facts.append(
                {
                    "kind": "numerator_denominator_fact",
                    "metric_key": metric.key,
                    **reconciliation_numbers,
                    "claim": nd_claim,
                    "evidence_refs": q0_refs,
                }
            )
        verified_facts.append(
            {
                "kind": "data_quality_gate",
                "metric_key": metric.key,
                "quality_status": reconciliation.quality_status,
                "trust_level": reconciliation.trust_level,
                "independently_verified": reconciliation.independently_verified,
                "comparability_verdict": reconciliation.comparability_verdict,
                "blocks_attribution": reconciliation.blocks_attribution,
                "claim": (
                    f"数据质量与可比性核验状态：{reconciliation.quality_status}"
                    f"（可信等级：{reconciliation.trust_level}，可比性：{reconciliation.comparability_verdict}）。"
                ),
                "evidence_refs": q0_refs,
            }
        )
        for b in reconciliation.blockers:
            pending_verification.append(
                {
                    "kind": "data_quality_blocker",
                    "code": b.code,
                    "issue_category": b.resolved_issue_category,
                    "period": b.period,
                    "evidence_status": "pending_verification",
                    "claim": b.message,
                    "action": "请先修复数据缺口或对齐指标口径后再发起归因分析。",
                }
            )
        for w in reconciliation.warnings:
            pending_verification.append(
                {
                    "kind": "data_quality_warning",
                    "code": w.code,
                    "issue_category": w.resolved_issue_category,
                    "period": w.period,
                    "evidence_status": "pending_verification",
                    "claim": w.message,
                    "action": "请核实该告警项是否影响业务解读。",
                }
            )

    if l0_baseline_status == "insufficient_history":
        pending_verification.append(
            {
                "kind": "insufficient_history",
                "code": "insufficient_history",
                "evidence_status": "pending_verification",
                "claim": "历史有效周期不足（少于 7 期），当前仅对比指定的两期数据，异常检测模型未判断此次变化属于「正常」还是「异常」。",
                "action": "建议补充至少 4–8 周完整历史数据以建立稳健基线与季节性参考。",
            }
        )

    # --- Bucket 2: Quantified Change Contributions ---
    top_contrib_text = "无已确认闭合构成因子"
    if factor_decomp.get("performed") and factor_decomp.get("closure_verified"):
        for f in factor_decomp.get("factors") or []:
            c_disp = f.get("contribution_display")
            c_unit = f.get("contribution_unit") or delta_unit
            sh_pct = round(float(f.get("share") or 0.0) * 100.0, 1)
            quantified_contributions.append(
                {
                    "level": "L1_factor",
                    "metric_key": f["metric_key"],
                    "metric_name": f["metric_name"],
                    "role": f["role"],
                    "base_value": f["base_value"],
                    "target_value": f["target_value"],
                    "contribution": f["contribution"],
                    "contribution_display": c_disp,
                    "contribution_unit": c_unit,
                    "share": f["share"],
                    "closure_verified": True,
                    "claim": (
                        f"构成因子「{f['metric_name']}」由 {f['base_value']} 变至 {f['target_value']}，"
                        f"量化贡献 {c_disp:+.2f} {c_unit}（占总变化比重 {sh_pct:.1f}%）。"
                    ),
                    "evidence_refs": [r for r in evidence_refs if r.startswith(("Q", "A"))][:4],
                }
            )
        if factor_decomp.get("factors"):
            f0 = factor_decomp["factors"][0]
            top_contrib_text = f"{f0['metric_name']}（{float(f0['contribution_display']):+.2f} {f0.get('contribution_unit') or delta_unit}）"
    elif factor_decomp.get("note"):
        f_status = str(factor_decomp.get("status") or "no_confirmed_factors")
        is_factor_uncomputable = f_status in (
            "factor_scope_restricted",
            "factor_rollup_restricted",
            "factor_scope_unverified",
            "factor_scope_ambiguous_parent",
            "factor_subgrain_restricted",
            "missing_factor_values",
            "closure_failed",
        )
        pending_verification.append(
            {
                "kind": "factor_not_computable" if is_factor_uncomputable else "factor_gap",
                "code": f_status,
                "status_label": "因子不可计算" if is_factor_uncomputable else "未配置因子关系",
                "evidence_status": "pending_verification",
                "applicable_scope": factor_decomp.get("applicable_scope"),
                "claim": str(factor_decomp["note"]),
                "action": (
                    "主指标监控与数值核算仍正常有效；如需在当前对象启用因子拆解，请先核实该对象对应中间因子分母/数据完整性后重新核验并发布。"
                    if is_factor_uncomputable
                    else "如存在经证明的乘积或加总分解等式，请在语义指标库中登记并人工确认构成因子关系。"
                ),
            }
        )

    concentrated_text = "未定位到单一集中切片"
    for bd in dimension_breakdowns:
        if bd.get("closure_verified") and bd.get("top_items"):
            top_s = bd["top_items"][0]
            if concentrated_text == "未定位到单一集中切片":
                concentrated_text = (
                    f"{bd['dimension_label']}={top_s['slice']}"
                    f"（{float(top_s['contribution_display']):+.2f} {bd.get('contribution_unit') or delta_unit}）"
                )
            for item in bd["top_items"]:
                own_d = item.get("own_delta_display")
                own_note = (
                    f"（自身读数由 {float(item['base_value']):.2f}{unit} 变至 {float(item['target_value']):.2f}{unit}，自身变化 {float(own_d):+.2f} {delta_unit}）"
                    if (own_d is not None and item.get("base_value") is not None and item.get("target_value") is not None)
                    else ""
                )
                quantified_contributions.append(
                    {
                        "level": "L2_dimension",
                        "dimension_key": bd["dimension_key"],
                        "dimension_label": bd["dimension_label"],
                        "cross_dimension_additive": False,
                        "basis": item.get("basis") or "net_ratio",
                        "slice": item["slice"],
                        "base_numerator": item.get("base_numerator"),
                        "target_numerator": item.get("target_numerator"),
                        "base_denominator": item.get("base_denominator"),
                        "target_denominator": item.get("target_denominator"),
                        "base_value": item.get("base_value"),
                        "target_value": item.get("target_value"),
                        "own_delta": item.get("own_delta"),
                        "own_delta_display": own_d,
                        "contribution": item.get("contribution"),
                        "contribution_display": item.get("contribution_display"),
                        "contribution_unit": bd.get("contribution_unit") or delta_unit,
                        "share": item.get("share"),
                        "closure_verified": True,
                        "claim": (
                            f"维度「{bd['dimension_label']}」切片「{item['slice']}」{own_note}量化贡献 "
                            f"{float(item['contribution_display']):+.2f} {bd.get('contribution_unit') or delta_unit}"
                            "（独立切面，禁止与其他维度或构成因子贡献相加）。"
                        ),
                        "evidence_refs": [r for r in evidence_refs if r.startswith(("Q", "A"))][:4],
                    }
                )
            if isinstance(bd.get("unallocated_deduction"), Mapping):
                ud = bd["unallocated_deduction"]
                quantified_contributions.append(
                    {
                        "level": "L2_dimension_unallocated_deduction",
                        "dimension_key": bd["dimension_key"],
                        "dimension_label": bd["dimension_label"],
                        "cross_dimension_additive": False,
                        "allocated_to_slices": False,
                        "base_deduction": ud.get("base_deduction"),
                        "target_deduction": ud.get("target_deduction"),
                        "contribution": ud.get("contribution"),
                        "contribution_display": ud.get("contribution_display"),
                        "contribution_unit": ud.get("contribution_unit") or delta_unit,
                        "closure_verified": True,
                        "claim": str(ud.get("note") or ""),
                        "evidence_refs": [],
                    }
                )
            if bd.get("others"):
                oth = bd["others"]
                quantified_contributions.append(
                    {
                        "level": "L2_dimension_others",
                        "dimension_key": bd["dimension_key"],
                        "dimension_label": bd["dimension_label"],
                        "cross_dimension_additive": False,
                        "slice": oth["slice"],
                        "count": oth["count"],
                        "contribution": oth["contribution"],
                        "contribution_display": oth["contribution_display"],
                        "contribution_unit": bd.get("contribution_unit") or delta_unit,
                        "closure_verified": True,
                        "claim": (
                            f"维度「{bd['dimension_label']}」其余 {oth['count']} 项合计贡献 "
                            f"{float(oth['contribution_display']):+.2f} {bd.get('contribution_unit') or delta_unit}。"
                        ),
                        "evidence_refs": [],
                    }
                )
        elif bd.get("note") and bd.get("status") != "single_segment_only":
            pending_verification.append(
                {
                    "kind": "dimension_drill_limit",
                    "code": str(bd.get("status") or "dimension_stopped"),
                    "dimension_key": bd.get("dimension_key"),
                    "evidence_status": "pending_verification",
                    "claim": str(bd["note"]),
                    "action": f"如需按「{bd.get('dimension_label')}」精确量化贡献，请补充该维度对应的分子与分母归属字段。",
                }
            )

    # --- Bucket 3: Evidenced Associations (NEVER causal proof!) ---
    related_event_clues: list[dict[str, Any]] = []
    for ev in l3.get("enriched_events") or []:
        sample_rows = [dict(r) for r in (ev.get("sample_rows") or [])[:5] if isinstance(r, Mapping)]
        interval_summary = None
        if sample_rows and any(
            (r.get("end_time") or r.get("end")) for r in sample_rows
        ):
            union_res = merge_time_intervals(sample_rows)
            if union_res.merged_intervals:
                interval_summary = union_res.to_dict()
        ev_refs = [r for r in (ev.get("stat_query_ref"), ev.get("sample_query_ref"), ev.get("differ_analysis_ref")) if r]
        norm_enrich = normalize_event_enrichment(ev)
        ev_window = dict(ev.get("event_window") or {}) if isinstance(ev.get("event_window"), Mapping) else {}
        ev_rule_version = str(ev.get("rule_version") or ev_window.get("rule_version") or "default_unconfirmed")
        ev_rule_source = str(ev.get("rule_source") or ev_window.get("rule_source") or "unconfirmed_default")
        ev_tz = str(ev.get("timezone") or ev_window.get("timezone") or "")
        ev_req_onsite = bool(ev.get("require_onsite_confirmation", True))
        ev_obj_scope = dict(ev.get("full_object_scope") or {}) if isinstance(ev.get("full_object_scope"), Mapping) else {}
        ev_obj_label = str(ev.get("full_object_label") or ev.get("entity_label") or "")

        # Extract verbatim timestamp, provenance & human-readable detail summary from first sample row (zero fabrication!)
        sample_snippet = ""
        sample_ts = ""
        sample_biz_period = ""
        sample_rec_id: str | None = None
        sample_trace_ref = ""
        sample_trace_degraded = bool(ev.get("trace_degraded", False))
        sample_inclusion = str(ev.get("inclusion_reason") or "")
        if sample_rows:
            r0 = sample_rows[0]
            if r0.get("full_object_label"):
                ev_obj_label = str(r0["full_object_label"])
            if isinstance(r0.get("full_object_scope"), Mapping) and r0.get("full_object_scope"):
                ev_obj_scope = dict(r0["full_object_scope"])
            sample_ts = str(r0.get("event_timestamp") or "").strip()
            sample_biz_period = str(r0.get("business_period") or "").strip()
            if r0.get("source_record_id") is not None and str(r0.get("source_record_id")).strip():
                sample_rec_id = str(r0["source_record_id"]).strip()
            sample_trace_ref = str(r0.get("trace_ref") or "").strip()
            if "trace_degraded" in r0:
                sample_trace_degraded = bool(r0["trace_degraded"])
            if r0.get("inclusion_reason") and not sample_inclusion:
                sample_inclusion = str(r0["inclusion_reason"])
            if not sample_ts:
                ts_parts = [
                    str(v).strip()
                    for k, v in r0.items()
                    if k not in _PROVENANCE_META_KEYS
                    and not isinstance(v, (dict, list))
                    and v is not None
                    and str(v).strip()
                    and any(tk in str(k).lower() for tk in ("time", "date", "_ts"))
                ]
                sample_ts = ts_parts[0] if ts_parts else ""
            detail_parts = [
                f"{k}={v}" if not any(dk in str(k).lower() for dk in ("summary", "desc", "detail", "message", "note")) else str(v)
                for k, v in r0.items()
                if k not in _PROVENANCE_META_KEYS
                and not isinstance(v, (dict, list))
                and v is not None
                and str(v).strip()
                and str(v).strip() != str(ev.get("event_type") or "")
                and not any(sk in str(k).lower() for sk in ("time", "date", "_ts"))
            ]
            if detail_parts:
                sample_snippet = "；".join(detail_parts[:4])[:240]

        win_text = ""
        if ev_window.get("start_period") and ev_window.get("end_period"):
            lag_v = ev_window.get("lag_periods", 0)
            win_text = f"{ev_window['start_period']}~{ev_window['end_period']}（lag={lag_v}）"
        trace_label = (
            f"记录标识 {sample_rec_id}"
            if sample_rec_id
            else (f"追溯引用 {sample_trace_ref}（无主键，追溯已降级）" if sample_trace_ref else "")
        )
        detail_clause = ""
        bits = [
            x
            for x in (
                f"归属对象 {ev_obj_label}" if ev_obj_label else "",
                f"业务期 {sample_biz_period}" if sample_biz_period else "",
                f"时间 {sample_ts}{f' ({ev_tz})' if ev_tz else ''}" if sample_ts else "",
                trace_label,
                f"窗口 {win_text}" if win_text else "",
                f"原始记录：{sample_snippet}" if sample_snippet else "",
            )
            if x
        ]
        if bits:
            detail_clause = f"（{'，'.join(bits)}）"

        clean_samples = sample_rows
        if restricted:
            clean_samples = [
                {k: v for k, v in sr.items() if k not in ("datasource", "table_name")}
                for sr in sample_rows
            ]

        related_event_clues.append({
            "event_type": ev["event_type"],
            "entity_label": ev.get("entity_label"),
            "channel_key": ev.get("channel_key") or None,
            "channel_label": ev.get("channel_label") or None,
            "event_type_column": ev.get("event_type_column") or None,
            "full_object_scope": ev_obj_scope,
            "full_object_label": ev_obj_label or None,
            "business_period": sample_biz_period or None,
            "timestamp": sample_ts or None,
            "event_timestamp": sample_ts or None,
            "local_timestamp": (str(sample_rows[0].get("local_timestamp") or "") if sample_rows else "") or None,
            "applied_tz_basis": (str(sample_rows[0].get("applied_tz_basis") or "") if sample_rows else "") or None,
            "timezone": ev_tz or None,
            "source_record_id": sample_rec_id,
            "trace_ref": sample_trace_ref or None,
            "trace_degraded": sample_trace_degraded,
            "event_window": ev_window or None,
            "rule_version": ev_rule_version,
            "rule_source": ev_rule_source,
            "inclusion_reason": sample_inclusion or None,
            "require_onsite_confirmation": ev_req_onsite,
            "anom_event_rows": ev.get("anom_event_rows"),
            "summary": sample_snippet or None,
            "sample_rows": clean_samples,
            "evidence_refs": ev_refs,
        })
        evidenced_associations.append(
            {
                "kind": "enriched_event",
                "event_type": ev["event_type"],
                "entity_key": ev.get("entity_key"),
                "entity_label": ev.get("entity_label"),
                "channel_key": ev.get("channel_key") or None,
                "channel_label": ev.get("channel_label") or None,
                "event_type_column": ev.get("event_type_column") or None,
                "full_object_scope": ev_obj_scope,
                "full_object_label": ev_obj_label,
                "business_period": sample_biz_period or None,
                "event_timestamp": sample_ts or None,
                "local_timestamp": (str(sample_rows[0].get("local_timestamp") or "") if sample_rows else "") or None,
                "applied_tz_basis": (str(sample_rows[0].get("applied_tz_basis") or "") if sample_rows else "") or None,
                "timezone": ev_tz or None,
                "source_record_id": sample_rec_id,
                "trace_ref": sample_trace_ref or None,
                "trace_degraded": sample_trace_degraded,
                "event_window": ev_window or None,
                "rule_version": ev_rule_version,
                "rule_source": ev_rule_source,
                "inclusion_reason": sample_inclusion or None,
                "require_onsite_confirmation": ev_req_onsite,
                "hop": ev.get("hop", 0),
                "evidence_status": "record_supported",
                "anom_hit_entities": ev.get("anom_hit_entities"),
                "anom_cohort_size": ev.get("anom_cohort_size"),
                "anom_event_rows": ev.get("anom_event_rows"),
                "ctrl_hit_entities": ev.get("ctrl_hit_entities"),
                "ctrl_cohort_size": ev.get("ctrl_cohort_size"),
                "lift": norm_enrich["lift"],
                "lift_status": norm_enrich["lift_status"],
                "lift_note": norm_enrich["lift_note"],
                "self_history_basis": norm_enrich["self_history_basis"],
                "p_adj": ev.get("p_adj"),
                "interval_union": interval_summary,
                "sample_rows": clean_samples,
                "evidence_refs": ev_refs,
                "causal_disclaimer": "该事件经对象范围隔离、业务确认时间窗及对照组/自身历史突发校验，属于有记录支持的关联线索，不等同于已证实的因果根因，仍需现场复核。",
                "claim": (
                    f"关联事件「{ev['event_type']}」（第 {ev.get('hop', 0)} 跳，对象「{ev_obj_label or ev.get('entity_label')}」）{detail_clause}"
                    f"{norm_enrich['claim_clause']}；属有记录支持的关联线索，待现场核实。"
                ),
            }
        )

    for cc in l3.get("cochange_drivers") or []:
        if cc.get("cochanged"):
            cc_refs = [r for r in (cc.get("query_ref"), cc.get("analysis_ref")) if r]
            evidenced_associations.append(
                {
                    "kind": "upstream_cochange",
                    "driver_metric_key": cc["driver_metric_key"],
                    "driver_metric_name": cc["driver_metric_name"],
                    "lag_periods": cc.get("lag_periods", 0),
                    "evidence_status": "correlated_only",
                    "evidence_refs": cc_refs,
                    "causal_disclaimer": "上游伴随波动仅表明统计共变相关性，不构成因果定论，请结合业务记录复核。",
                    "claim": (
                        f"上游指标「{cc['driver_metric_name']}」（领先 {cc.get('lag_periods', 0)} 期）"
                        "呈现伴随波动（仅相关线索，尚待现场核实）。"
                    ),
                }
            )

    # --- Bucket 4: Pending Onsite Verification ---
    if unauthorized_skipped > 0:
        pending_verification.append(
            {
                "kind": "unauthorized_upstream",
                "code": "unauthorized_upstream_skipped",
                "status_label": "跨源权限受限",
                "evidence_status": "pending_verification",
                "claim": f"当前主体对 {unauthorized_skipped} 个关联数据源无访问权限，已按安全边界停止跨源下钻。",
                "action": "如需查看上游关联事件或因子，请向管理员申请对应数据源授权。",
            }
        )

    unverifiable_bindings = [dict(x) for x in (l3.get("unverifiable_event_bindings") or []) if isinstance(x, Mapping)]
    for uv in unverifiable_bindings:
        miss_keys = list(uv.get("missing_scope_keys") or [])
        pending_verification.append(
            {
                "kind": "event_ownership_unverifiable",
                "code": "event_ownership_unverifiable",
                "status_label": "事件归属无法核实",
                "entity_key": uv.get("entity_key"),
                "entity_label": uv.get("entity_label"),
                "missing_scope_keys": miss_keys,
                "evidence_status": "pending_verification",
                "claim": f"事件归属无法核实：{uv.get('reason') or '事件表缺少上级归属键映射，已阻止跨组织/跨上级误关联。'}",
                "action": str(
                    uv.get("action")
                    or f"请在业务建模或实体事件映射中补充上级归属列（{', '.join(miss_keys) or '父级编码'}）后再重新归因。"
                ),
            }
        )

    unconfirmed_rule_bindings = [dict(x) for x in (l3.get("unconfirmed_event_rule_bindings") or []) if isinstance(x, Mapping)]
    for ur in unconfirmed_rule_bindings:
        pending_verification.append(
            {
                "kind": "event_rule_unconfirmed",
                "code": "event_window_rule_unconfirmed",
                "status_label": "规则未确认",
                "entity_key": ur.get("entity_key"),
                "entity_label": ur.get("entity_label"),
                "evidence_status": "pending_verification",
                "claim": f"事件时间窗口规则未确认：{ur.get('note') or '当前事件绑定尚未经业务人员确认允许回溯期数，已按保守严格当期（lag=0）执行。'}",
                "action": "请业务人员在「AI 业务建模中心 → 待我确认」明确事件归属时间窗口并重新发布。",
            }
        )

    frozen_policy_issues = [dict(x) for x in (l3.get("frozen_policy_issues") or []) if isinstance(x, Mapping)]
    for fi in frozen_policy_issues:
        pending_verification.append(
            {
                "kind": "frozen_policy_repro_limit",
                "code": str(fi.get("code") or "frozen_policy_issue"),
                "status_label": str(fi.get("label") or "历史规则不可精确重现"),
                "entity_key": fi.get("entity_key"),
                "entity_label": fi.get("entity_label"),
                "evidence_status": "pending_verification",
                "claim": str(fi.get("reason") or "部分历史事件通道受权限、数据源状态或旧版快照限制，无法按原规则读取。"),
                "action": str(fi.get("action") or "请核查数据源授权与表结构，或显式按当前已发布规则重评。"),
            }
        )

    event_time_issues = [dict(x) for x in (l3.get("event_time_issues") or []) if isinstance(x, Mapping)]
    for ti in event_time_issues:
        pending_verification.append(
            {
                "kind": "event_timestamp_issue",
                "code": str(ti.get("code") or "event_timestamp_unparseable_or_ambiguous"),
                "status_label": str(ti.get("label") or "事件时间无法可靠归属"),
                "entity_key": ti.get("entity_key"),
                "entity_label": ti.get("entity_label"),
                "unparseable_count": int(ti.get("unparseable_count") or 0),
                "ambiguous_timezone_count": int(ti.get("ambiguous_timezone_count") or 0),
                "evidence_status": "pending_verification",
                "claim": str(ti.get("reason") or "部分事件记录时间格式无法解析或缺少已确认存储时区，已从计数与线索中剔除。"),
                "action": str(ti.get("action") or "请检查源表事件时间字段规范并确认存储时区后重试。"),
            }
        )

    event_evidence_completeness = [
        dict(x) for x in (l3.get("event_evidence_completeness") or []) if isinstance(x, Mapping)
    ]
    event_completeness_issues = [
        dict(x) for x in (l3.get("event_completeness_issues") or []) if isinstance(x, Mapping)
    ]
    partial_observed_events = [
        dict(x) for x in (l3.get("partial_observed_events") or []) if isinstance(x, Mapping)
    ]
    for ci in event_completeness_issues:
        pending_verification.append(
            {
                "kind": "event_evidence_incomplete",
                "code": str(ci.get("code") or "current_event_evidence_incomplete"),
                "stage": str(ci.get("stage") or "current_window"),
                "status_label": str(ci.get("label") or "事件取证未读全"),
                "entity_key": ci.get("entity_key"),
                "entity_label": ci.get("entity_label"),
                "channel_label": ci.get("channel_label"),
                "truncated_by": ci.get("truncated_by"),
                "pages_fetched": int(ci.get("pages_fetched") or 0),
                "groups_scanned": int(ci.get("groups_scanned") or 0),
                "rows_scanned": int(ci.get("rows_scanned") or 0),
                "evidence_status": "pending_verification",
                "claim": str(ci.get("reason") or "事件取证达到查询预算上限未能读全，禁止以残缺数据断言未命中或显著关联。"),
                "action": str(
                    ci.get("action")
                    or "请缩小业务对象范围、补充事件筛选条件（filter_sql）或拆分高频日志通道后重新核查。"
                ),
            }
        )

    event_windows_checked = [dict(x) for x in (l3.get("event_windows_checked") or []) if isinstance(x, Mapping)]
    if not evidenced_associations and (reconciliation is None or not reconciliation.blocks_attribution):
        if unverifiable_bindings or frozen_policy_issues or event_completeness_issues:
            # Ownership check, frozen-policy reproducibility limit, or incomplete event evidence
            # already halted/disclosed cleanly; NEVER falsely claim "no matching records exist"!
            pass
        else:
            win_clause = ""
            if event_windows_checked:
                w0 = event_windows_checked[0]
                if w0.get("start_period") and w0.get("end_period"):
                    win_clause = (
                        f"在允许取证窗口 {w0['start_period']} ~ {w0['end_period']}"
                        f"（lag={w0.get('lag_periods', 0)}，规则 {w0.get('rule_version') or 'default'}）内"
                    )
            pending_verification.append(
                {
                    "kind": "missing_event_evidence",
                    "code": "no_confirmed_event_explanation",
                    "status_label": "没有匹配记录",
                    "evidence_status": "pending_verification",
                    "claim": (
                        f"当前{win_clause}未命中已确认的关联事件记录或上游驱动证据"
                        f"（{domain_copy['no_event_parenthetical']}）。"
                    ),
                    "action": domain_copy["no_event_action"],
                }
            )
    elif evidenced_associations:
        pending_verification.append(
            {
                "kind": "onsite_causal_confirmation",
                "code": "awaiting_field_confirmation",
                "status_label": "待现场确认",
                "evidence_status": "pending_verification",
                "claim": "以上关联事件和量化定位仅提供统计与记录线索，尚未经现场责任人确认具体业务根因。",
                "action": domain_copy["onsite_action"],
            }
        )

    if reconciliation is not None and reconciliation.blocks_attribution:
        ev_strength = "数据核验未通过（已阻断归因）"
    elif evidenced_associations and quantified_contributions:
        ev_strength = (
            "数值已核对 + 量化闭合 + 部分通道有记录支持（另存在未读全事件通道，待复核）"
            if event_completeness_issues
            else "数值已核对 + 量化闭合 + 有记录支持的关联线索（待现场确认）"
        )
    elif evidenced_associations:
        ev_strength = (
            "数值已核对 + 部分通道有记录支持（另存在未读全事件通道，待复核）"
            if event_completeness_issues
            else "数值已核对 + 有记录支持的关联线索（无闭合因子拆解，待现场确认）"
        )
    elif event_completeness_issues and quantified_contributions:
        ev_strength = "数值已核对 + 量化闭合（事件取证未读全，已保留已见记录，未输出完整事件结论）"
    elif event_completeness_issues:
        ev_strength = "仅完成指标数值核对（事件取证未读全，已保留已见记录，未输出完整事件结论）"
    elif unverifiable_bindings and quantified_contributions:
        ev_strength = "数值已核对 + 量化闭合（事件归属无法核实，已按安全边界停止事件取证）"
    elif unverifiable_bindings:
        ev_strength = "仅完成指标数值核对（事件归属无法核实，已按安全边界停止事件取证）"
    elif quantified_contributions:
        ev_strength = "数值已核对 + 量化闭合（允许窗口内无匹配事件，待现场核查）"
    else:
        ev_strength = "仅完成指标数值核对（无闭合因子/事件线索）"

    next_action = (
        pending_verification[0]["action"]
        if pending_verification
        else domain_copy["fallback_action"]
    )
    excluded_hypotheses = [
        {"event_type": p.get("event_type"), "reason": p.get("reason")}
        for p in (l3.get("pruned_background_events") or [])
    ]

    fact_card = {
        "anomaly_magnitude": (
            f"{delta_val:+.2f} {delta_unit}（{b_val:.2f}{unit} → {t_val:.2f}{unit}）"
            if (b_val is not None and t_val is not None and delta_val is not None)
            else "无法计算（缺少有效数值）"
        ),
        "top_contributor": top_contrib_text,
        "concentrated_object": concentrated_text,
        "evidence_strength": ev_strength,
        "next_verification_action": next_action,
        "reconciliation_numbers": reconciliation_numbers,
        "related_event_clues": related_event_clues,
        "event_window_rules": event_windows_checked,
        "unverifiable_event_bindings": unverifiable_bindings,
        "unconfirmed_event_rule_bindings": unconfirmed_rule_bindings,
        "frozen_policy_issues": frozen_policy_issues,
        "event_time_issues": event_time_issues,
        "event_evidence_completeness": event_evidence_completeness,
        "event_completeness_issues": event_completeness_issues,
        "partial_observed_events": partial_observed_events,
        "factor_scope_status": str(factor_decomp.get("status") or ""),
        "domain_family": domain_copy["domain"],
        "alternative_views_note": (
            "构成因子拆解与业务维度下钻属于不同分析视角，严禁跨视角或跨维度相加。"
            if (factor_decomp.get("closure_verified") and any(b.get("closure_verified") for b in dimension_breakdowns))
            else None
        ),
        "offset_items": list(factor_decomp.get("offset_items") or []),
        "unexplained_residual": factor_decomp.get("residual"),
        "excluded_hypotheses": excluded_hypotheses,
    }

    return (
        {
            "verified_facts": verified_facts,
            "quantified_contributions": quantified_contributions,
            "evidenced_associations": evidenced_associations,
            "pending_verification": pending_verification,
        },
        fact_card,
    )


def _render_fact_card_markdown(
    *,
    metric: SemanticMetric,
    scope_label: str,
    base_period: str,
    target_period: str,
    status: str,
    conclusions: Mapping[str, list[dict[str, Any]]],
    fact_card: Mapping[str, Any],
) -> str:
    """Deterministic, zero-hallucination Markdown rendering of the four-tier conclusions."""
    lines: list[str] = [
        f"### 指标「{metric.name}（`{metric.key}`）」检查与归因结论",
        f"- **分析范围**：`{scope_label or '全量口径'}` · 对比周期 `{base_period}` → `{target_period}` · 状态 `{status}`",
        f"- **结论摘要卡**：变化幅度 `{fact_card['anomaly_magnitude']}` ｜ 最大贡献 `{fact_card['top_contributor']}` ｜ 集中对象 `{fact_card['concentrated_object']}` ｜ 证据强度：{fact_card['evidence_strength']}",
        "",
        "#### 1. 已验证的计算事实",
    ]
    for item in conclusions["verified_facts"] or [{"claim": "无已验证数值事实。"}]:
        lines.append(f"- {item['claim']}")

    lines.append("\n#### 2. 已量化的变化贡献")
    if conclusions["quantified_contributions"]:
        for item in conclusions["quantified_contributions"]:
            lines.append(f"- {item['claim']}")
    else:
        lines.append("- 本次未生成闭合的量化贡献拆解（已停在可验证父层或被数据质量门禁阻断）。")

    lines.append("\n#### 3. 有证据支持的关联原因（非因果定论）")
    if conclusions["evidenced_associations"]:
        for item in conclusions["evidenced_associations"]:
            lines.append(f"- [{item.get('evidence_status')}] {item['claim']}")
    elif fact_card.get("event_completeness_issues"):
        lines.append(
            "- 事件取证在查询预算内未读全（未输出完整计数、历史低频或显著关联定性；主指标与构成因子不受影响，以下保留截断前已见原始记录供核查）："
        )
        for po in (fact_card.get("partial_observed_events") or [])[:5]:
            sr0 = (po.get("sample_rows") or [{}])[0] if po.get("sample_rows") else {}
            rid_t = f"，样本记录 {sr0['source_record_id']}" if sr0.get("source_record_id") else ""
            bp_t = f"，业务期 {sr0['business_period']}" if sr0.get("business_period") else ""
            lines.append(
                f"  - [partial_observed · {po.get('coverage_status')}] 事件「{po.get('event_type')}」"
                f"（通道 {po.get('channel_label') or '未标注'}{bp_t}{rid_t}）：{po.get('completeness_note') or ''}"
            )
    elif fact_card.get("unverifiable_event_bindings") or fact_card.get("frozen_policy_issues"):
        lines.append("- 事件取证因归属校验或历史规则快照限制已按安全边界停止（详见第 4 栏，不作「未命中」结论）。")
    elif status in ("blocked_by_data_quality", "checked") or fact_card.get("event_coverage") == "events_not_run":
        lines.append("- 因前置数据质量/口径核对未通过或当前为纯核对检查，尚未执行关联事件取证核查（不等同于已查无记录）。")
    else:
        lines.append("- 在已核查的对象和时间窗内未命中记录。" if fact_card.get("event_coverage") == "events_no_hits"
                     else "- 当前事件覆盖不足，无法确定窗口内是否有匹配记录。")

    lines.append("\n#### 4. 尚待现场核实的原因与下一步动作")
    for item in conclusions["pending_verification"] or [{"claim": "请核对原始业务记录并补充现场复核结论。", "action": "补充现场确认记录。"}]:
        act = f"（建议：{item['action']}）" if item.get("action") else ""
        lines.append(f"- {item['claim']}{act}")

    lines.append("\n*说明：所有数值均由确定性程序计算；统计关联与记录线索不等同于确定因果关系，须结合现场复核确认。*")
    return "\n".join(lines)
