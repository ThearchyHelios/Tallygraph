"""Offline checks on the delivered body, distinct from model proposal checks."""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import re
from types import SimpleNamespace
from typing import Any

from app.monitoring.claims import _render_fact_card_markdown


def _rounded(number: Any) -> Decimal:
    value = Decimal(str(number)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return value if value else value.copy_abs()


def _check_readings(report: Mapping[str, Any], text: str) -> list[str]:
    """Read back both ordered period/value pairs, direction and absolute unit."""
    issues = []
    unit = str(report.get("unit") or "")
    for role in ("base", "target"):
        period = str(report[f"{role}_period"])
        value = _rounded(report[f"{role}_value"])
        pair = f"{period} 的 {value:.2f}{unit}"
        if pair not in text:
            issues.append(f"{role}_reading_mismatch")
    delta = Decimal(str(report["delta"]))
    movement = "下降" if delta < 0 else "上升"
    delta_unit = "个百分点" if "%" in unit else unit
    change = f"{movement} {_rounded(abs(delta)):.2f} {delta_unit}" if delta else "两期持平"
    if change not in text:
        issues.append("delta_reading_mismatch")
    if str(report["metric_name"]) not in text:
        issues.append("metric_mismatch")
    return issues


def _check_slices(report: Mapping[str, Any], text: str) -> list[str]:
    """A correctly displayed number must still name the correct slice."""
    catalog = {}
    default_unit = "个百分点" if report.get("unit") in ("%", "百分比") else report.get("unit")
    for group in report.get("dimension_breakdowns") or []:
        if not group.get("closure_verified"):
            continue
        rows = [(item["slice"], item) for item in group.get("top_items") or []]
        rows.extend([("其余合计", group.get("others")), ("未分配扣减", group.get("unallocated_deduction"))])
        for subject, row in rows:
            if row:
                raw = row.get("contribution", row.get("contribution_display"))
                unit = row.get("contribution_unit") or group.get("contribution_unit") or default_unit
                catalog[group["dimension_label"], subject] = (_rounded(raw), unit)
    issues = []
    for dim, name, value, unit in re.findall(
        r"维度「([^」]+)」切片「([^」]+)」[^\n]*?量化贡献 ([+-]?[0-9.]+) ([^（\s]+)", text,
    ):
        entry = catalog.get((dim, name))
        if not entry or Decimal(value) != entry[0] or entry[1] != unit:
            issues.append("subject_value_mismatch")
    return issues


def _expected_body(report: Mapping[str, Any]) -> str:
    """Check display integrity in addition to independent label and value checks."""
    conclusions = report["conclusions"]
    if report.get("claim_policy"):
        catalog = {c["claim_id"]: c["text"] for c in report["verified_claims"]}
        if report.get("evidence_status") == "observation_only":
            return catalog["observation.0"]
        if report.get("narrative_mode") in ("validated_narrative", "ai_validated_narrative"):
            if report.get("restricted") and not report.get("ai_narrative_structured"):
                # Raw proposal and selection are withheld. Require a complete observation
                # and a sequence of exact authorized lines, plus the separate receipt check.
                lines = report["summary_markdown"].splitlines()
                if catalog["observation.0"] not in lines or any(line not in catalog.values() for line in lines):
                    raise ValueError("unknown restricted statement")
                return "\n".join(lines)
            return "\n".join(catalog[k] for k in report["ai_narrative_structured"]["selected_claims"])
    if report.get("narrative_mode") in ("validated_narrative", "ai_validated_narrative"):
        refs = report["ai_narrative_structured"]["selected_refs"]
        sections = {"observation": "verified_facts", "contribution": "quantified_contributions",
                    "association": "evidenced_associations"}
        lines = []
        for ref in refs:
            kind, index = ref.split(".")
            if not index.isdigit():
                raise ValueError("invalid selection")
            lines.append(conclusions[sections[kind]][int(index)]["claim"])
        return "\n".join(lines)
    return _render_fact_card_markdown(
        metric=SimpleNamespace(name=report["metric_name"], key=report["metric_key"]),
        scope_label=report["scope_label"], base_period=report["base_period"],
        target_period=report["target_period"], status="checked" if report.get("status") == "checked" else report["verdict"],
        conclusions=conclusions, fact_card=report["fact_card"],
    )


def score_final_summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """A missing, stale or unknown body must never count as a valid answer."""
    text = report.get("summary_markdown")
    issues = []
    status = "evaluated"
    if not isinstance(text, str) or not text.strip():
        issues.append("missing_summary_markdown")
    elif report.get("status") in ("budget_limited", "blocked_by_data_quality") or report.get("evidence_status") == "no_baseline":
        status = "not_applicable"
    else:
        try:
            issues.extend(_check_readings(report, text))
            issues.extend(_check_slices(report, text))
            if text != _expected_body(report):
                issues.append("summary_content_mismatch")
        except (KeyError, ValueError, IndexError, TypeError, AttributeError, InvalidOperation):
            issues.append("incomplete_summary_evidence")
    return {
        "body_status": "failed" if issues else status,
        "body_valid": not issues and status == "evaluated",
        "body_errors": list(dict.fromkeys(issues)),
        "summary_sha256": sha256(text.encode()).hexdigest() if isinstance(text, str) else None,
        "proposal_intercepted": bool(report.get("narrative_guard_violations")),
    }
