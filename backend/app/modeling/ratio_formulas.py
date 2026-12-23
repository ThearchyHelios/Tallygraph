"""Keep generated ratio candidates and their explanations on the same effective rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.db.models_modeling import ModelingCandidate
from app.modeling.compiler import apply_business_rules_to_candidate
from app.modeling.period_evidence import OPTIONS as PERIOD_OPTIONS


PRIMARY_SOURCE = "业务规范与数据结构联合起草"
FACTOR_SOURCE = "数据结构因子自动发现"
FACTOR_NAMES = ("中间量与分母之比", "分子与中间量之比")


def _role(candidate: ModelingCandidate) -> str:
    source = (candidate.provenance or [{}])[0]
    if not isinstance(source, Mapping):
        return ""
    # Older drafts predate the stable source tag.
    return source.get("ratio_role") or {PRIMARY_SOURCE: "primary", FACTOR_SOURCE: "factor"}.get(
        source.get("doc_title"), ""
    )


def is_generated_ratio(candidate: ModelingCandidate) -> bool:
    """Recognize earlier drafts too. Imported live definitions never belong to this generator."""
    payload = candidate.payload or {}
    tech = payload.get("technical") or {}
    return bool(
        candidate.kind == "metric"
        and tech.get("semantic_blueprint")
        and not tech.get("origin_live_id")
        and _role(candidate) in ("primary", "factor")
        and not {
            "technical.semantic_blueprint",
            "technical.sql_template",
            "technical.reconcile_spec",
        }.intersection(candidate.local_override_fields or [])
    )


def ratio_explanation(blueprint: Mapping[str, Any], spec: Mapping[str, Any]) -> tuple[str, str]:
    """The compiler resolves alternative bindings in the reconciliation plan, including daily ceilings."""
    numerator = f"Σ{blueprint['numerator_col']}"
    period = spec["period_assignment"]
    strategy = period["strategy"]
    if strategy == "calendar_lookup":
        calendar = period["calendar"]
        notes = [f"按日历 {calendar['table']}.{calendar['period']} 归期"]
    else:
        assignment = PERIOD_OPTIONS[strategy][1] if strategy in ("interval_start", "interval_end") else "按业务日"
        notes = [f"{assignment} {period['column']} 归期"]
    if spec.get("deduction_table"):
        deduction = blueprint.get("deduction") or blueprint["available_deduction"]
        numerator = f"({numerator} − Σ{deduction['amount_col']})"
        date = spec["deduction_period_column"]
        scope = " × ".join([*spec["deduction_scope_columns"].values(), date])
        basis = "登记日" if date == deduction.get("registration_date_col") else "发生日"
        notes.append(f"按{basis}归属扣减量，按 {scope} 汇总，每组扣减一次")

    if spec.get("denominator_dedup_column"):
        denominator = f"Σ去重（{spec['denominator_dedup_column']}）"
        grain = " × ".join(spec["denominator_dedup_grain"])
        notes.append(f"分母按 {grain} 分组去重，每组取最大值后求和")
    else:
        denominator = f"Σ{blueprint['denominator_col']}"
    formula = f"{numerator} ÷ {denominator}"
    return formula, f"{formula} × 100%。" + "。".join(notes) + "。"


def _describe(candidate: ModelingCandidate, factor_name: str = "") -> None:
    payload = dict(candidate.payload)
    tech = payload["technical"]
    if payload.get("unmapped_rules") or not tech.get("sql_template"):
        formula = "口径待确认"
        summary = "当前规则尚未生成可执行公式，请核对字段与业务规则。"
    else:
        formula, summary = ratio_explanation(tech["semantic_blueprint"], tech["reconcile_spec"])
    overrides = candidate.local_override_fields or []
    if factor_name and "label" not in overrides:
        label = f"{factor_name}（{formula}）"
        candidate.label = label if len(label) <= 200 else factor_name
    if "business_summary" not in overrides:
        payload["business_summary"] = summary
    candidate.payload = payload
    first, *remaining = candidate.provenance
    candidate.provenance = [{**first, "excerpt": formula}, *remaining]


def refresh_generated_ratios(candidates: Sequence[ModelingCandidate], targets: set[str] | None) -> None:
    """Refresh a whole derived family before hashing, trial calculation and product verification."""
    generated = {
        c.candidate_key: c
        for c in candidates
        if is_generated_ratio(c) and not c.payload.get("requires_reanalysis")
    }
    for link in candidates:
        if link.kind != "factor_link" or _role(link) != "factor":
            continue
        payload = dict(link.payload or {})
        parent = generated.get(payload.get("parent_metric_key"))
        keys = payload.get("factor_metric_keys") or []
        if not parent or len(keys) != 2 or not all(key in generated for key in keys):
            continue
        family = {parent.candidate_key, link.candidate_key, *keys}
        if targets is not None:
            if targets.isdisjoint(family):
                continue
            targets.update(family)

        front, back = (generated[key] for key in keys)
        # The intermediate amount is additive. Only the original denominator can be
        # deduplicated, and the deduction belongs solely to the original numerator.
        for child, name, excluded in (
            (front, FACTOR_NAMES[0], "deduction_date_rule"),
            (back, FACTOR_NAMES[1], "capacity_dedup_rule"),
        ):
            effective = dict(child.payload)
            for field in ("cross_day_attribution", "capacity_dedup_rule", "deduction_date_rule"):
                if field != excluded and parent.payload.get(field):
                    effective[field] = parent.payload[field]
                else:
                    effective.pop(field, None)
            if effective != child.payload:
                child.payload = effective
                apply_business_rules_to_candidate(child)
                child.revision += 1
            _describe(child, name)

        if "business_summary" not in (link.local_override_fields or []):
            payload["business_summary"] = (
                f"「{parent.label}」= {front.label} × {back.label}。先用未舍入的比值相乘，再换算为百分数。"
            )
            link.payload = payload

    for parent in generated.values():
        if _role(parent) == "primary" and (targets is None or parent.candidate_key in targets):
            _describe(parent)
