"""Compile statements from verified facts. Model output can select, never supply, text."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from typing import Any

from app.core.artifact_store import canonical_json, content_hash
from app.monitoring.claims import _render_fact_card_markdown

PREVIOUS_VERSION = "monitoring.claims.v1"
VERSION = "monitoring.claims.v2"
UNITS = {"percent": "%", "pp": "个百分点", "number": ""}


def display(raw, *, signed=False):
    value = Decimal(raw).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return format(value.copy_abs() if not value else value, "+.2f" if signed else ".2f")


def rankings(facts):
    change = Decimal(facts.get("delta", {}).get("value", 0))
    if not change:
        return
    groups = defaultdict(list)
    for f in facts.values():
        if f["kind"] in ("slice", "factor"):
            groups[f["group"]].append(f)
    for group, rows in groups.items():
        if len(rows) < 2 or not all(r["complete"] for r in rows):
            continue
        winner = (min if change < 0 else max)(Decimal(r["value"]) for r in rows)
        if change * winner <= 0:
            continue
        top = [r for r in rows if Decimal(r["value"]) == winner]
        label = rows[0]["label"]
        names = "、".join(str(r["display_name"]) for r in top)
        direction = "下降" if change < 0 else "上升"
        tie = "并列" if len(top) > 1 else ""
        yield {
            "group": group, "leaders": [r["subject"] for r in top], "subject": top[0]["subject"],
            "fact_refs": [r["fact_id"] for r in rows], "direction": "down" if change < 0 else "up",
            "text": f"在「{label}」内，{names} 对本次{direction}的贡献{tie}最大。",
        }


def rejection(candidate: dict, permitted: list[dict]) -> str | None:
    """Validate against the server-side catalog for this identity, not model-supplied values."""
    canonical = next((c for c in permitted if c["claim_id"] == candidate.get("claim_id")), None)
    if candidate.get("kind") == "confirmed_reason" and (not canonical or canonical["kind"] != "confirmed_reason"):
        return "unconfirmed_cause"
    if not canonical:
        return "insufficient_coverage" if candidate.get("kind") == "ranking" else "unknown_ref"
    checks = [
        ("run_id", "revision_conflict"), ("revision", "revision_conflict"), ("scope", "scope_mismatch"),
        ("fact_refs", "unknown_ref"), ("evidence_refs", "unknown_ref"),
        ("base_period", "period_mismatch"), ("target_period", "period_mismatch"),
        ("unit", "unit_mismatch"), ("direction", "direction_mismatch"),
        ("subject", "rank_mismatch" if canonical["kind"] == "ranking" else "subject_value_mismatch"),
        ("value", "subject_value_mismatch"), ("leaders", "rank_mismatch"),
    ]
    for field, code in checks:
        if canonical.get(field) != candidate.get(field):
            return code
    return None if canonical_json(candidate) == canonical_json(canonical) else "unbound_claim"


def _claim(ctx, kind, cid, refs, text, **details):
    run = ctx["source_run_id"]
    revision = ctx["report_revision"]
    return {
        "claim_id": cid, "kind": kind, "run_id": run, "revision": revision,
        "scope": ctx["scope"], "base_period": ctx["base_period"], "target_period": ctx["target_period"],
        "fact_refs": refs, "evidence_refs": [f"{run}/{revision}/{k}" for k in refs],
        "template_key": f"{ctx['claim_policy']}.{kind}", "text": text, **details,
    }


def catalog(report: dict, bundle: dict) -> list[dict[str, Any]]:
    # Older sealed claims must still compare byte for byte with their v1 catalog.
    policy = report.get("claim_policy", VERSION)
    ctx = {**bundle["context"], "claim_policy": PREVIOUS_VERSION if policy == PREVIOUS_VERSION else VERSION}
    facts = bundle["facts"]
    if not all(k in facts for k in ("base", "target", "delta")):
        return []
    change = facts["delta"]
    sign = Decimal(change["value"])
    direction = "up" if sign > 0 else "down" if sign < 0 else "flat"
    unit = UNITS.get(change["unit"], change["unit"])
    diff = ("上升" if sign > 0 else "下降") + f" {display(abs(sign))} {unit}" if sign else "两期持平"
    limit = ""
    if ctx["verification"] == "observation_only":
        limit = "读数仅供观察，缺少独立核验，不能列为已验证的计算事实。"
        if facts["coverage"]["value"] == "events_incomplete":
            limit += "事件取证不完整，无法确定匹配范围。"
    reading = (
        f"指标「{report['metric_name']}」（口径 v{ctx['metric_version']}）"
        f"从 {ctx['base_period']} 的 {display(facts['base']['value'])}{ctx['unit']} "
        f"变化至 {ctx['target_period']} 的 {display(facts['target']['value'])}{ctx['unit']}，{diff}。{limit}"
    )
    result = [_claim(ctx, "observation", "observation.0", ["base", "target", "delta", "quality"],
                     reading, subject=ctx["metric_key"], value=change["value"], unit=change["unit"], direction=direction)]
    if limit:
        return result
    for fid, f in facts.items():
        if f["kind"] in ("factor", "slice", "others", "unallocated_deduction"):
            amount = display(f["value"], signed=True)
            label = f["display_name"]
            if f["kind"] == "factor":
                subject = f"构成因子「{label}」"
            elif policy != PREVIOUS_VERSION and f["kind"] == "unallocated_deduction":
                subject = f"未分摊扣减（不归入「{f['label']}」任何切片）"
            else:
                subject = f"维度「{f['label']}」切片「{label}」"
                if policy != PREVIOUS_VERSION and f.get("basis") == "gross_output_before_unallocated_deduction":
                    subject += "（按扣减前产出）"
            suffix = "，部分抵消了总体变化" if f["offset"] else ""
            result.append(_claim(
                ctx, "contribution", "contribution." + fid, [fid, f["group"] + ".residual", "delta"],
                f"{subject}量化贡献 {amount} {unit}（独立拆解{suffix}）。",
                subject=f["subject"], value=f["value"], unit=f["unit"], direction=f["direction"],
                axis=f["object_path"]["axis"], group=f["group"],
            ))
        elif f["kind"] == "event":
            note = "取证覆盖不完整，" if facts["coverage"]["value"] != "events_observed" else ""
            result.append(_claim(ctx, "association", "association." + fid, [fid, "coverage"],
                                 f"{f['period']} 同期记录到「{f['subject']}」。{note}原因待现场核实。",
                                 subject=f["subject"]))
    for rank in rankings(facts):
        result.append(_claim(ctx, "ranking", "ranking." + rank["group"], rank.pop("fact_refs"),
                             rank.pop("text"), **rank))
    return result


def _matching_id(row):
    if row.get("level") == "L1_factor":
        return "metric", row.get("metric_key")
    if row.get("level") == "L2_dimension_unallocated_deduction":
        return row.get("dimension_key"), "未分配扣减"
    return row.get("dimension_key"), row.get("slice") or "其余合计"


def present(report, bundle):
    """Close the legacy and structured views over the same admissible statements."""
    report["claim_policy"] = VERSION
    allowed = catalog(report, bundle)
    report["verified_claims"] = allowed
    card, conclusions = report["fact_card"], report["conclusions"]
    card["event_coverage"] = bundle["facts"]["coverage"]["value"]
    if card["event_coverage"] != "events_no_hits":
        for pending in conclusions["pending_verification"]:
            if pending.get("code") == "no_confirmed_event_explanation":
                pending.update(status_label="缺少完整取证依据", claim="事件证据不足，无法确定窗口内是否有匹配记录。")
    focus = {"observation.0": allowed[0]} if allowed else {}
    for item in conclusions["verified_facts"]:
        if item["kind"] == "metric_change" and allowed:
            item.update(claim=allowed[0]["text"], claim_id=allowed[0]["claim_id"])
    ranks = {c["group"]: c for c in allowed if c["kind"] == "ranking"}
    for group, field in (("factor", "top_contributor"), ("dimension", "concentrated_object")):
        match = next((c for k, c in ranks.items() if k.startswith(group)), None)
        card[field] = match["text"] if match else "无完整可比较的排名"
    by_subject = {(c["axis"], c["subject"]): c for c in allowed if c["kind"] == "contribution"}
    rows = []
    for i, row in enumerate(conclusions["quantified_contributions"]):
        approved = by_subject.get(_matching_id(row))
        if approved and Decimal(str(row["contribution"])) == Decimal(approved["value"]):
            row.update(claim=approved["text"], claim_id=approved["claim_id"])
            focus[f"contribution.{i}"] = approved
            rows.append(row)
    conclusions["quantified_contributions"] = rows
    for i, row in enumerate(conclusions["evidenced_associations"]):
        approved = next((c for c in allowed if c["claim_id"] == f"association.event.{i}"), None)
        if approved:
            focus[f"association.{i}"] = approved

    if report["status"] in ("completed", "checked"):
        selected = (report.get("ai_narrative_structured") or {}).get("selected_refs")
        if selected and all(k in focus for k in selected) and allowed:
            body = "\n".join(focus[k]["text"] for k in selected)
            report["ai_narrative_structured"] = {
                "selected_refs": selected, "executive_summary": body,
                "selected_claims": [focus[k]["claim_id"] for k in selected],
            }
        else:
            if selected:
                report["narrative_mode"] = "fact_card_fallback"
                report["narrative_guard_violations"].append({
                    "code": "insufficient_coverage", "message": "所选声明缺少完整证据，已回退到检查结果。",
                })
                report["ai_narrative_structured"] = None
            body = _render_fact_card_markdown(
                metric=SimpleNamespace(name=report["metric_name"], key=report["metric_key"]),
                scope_label=report["scope_label"], base_period=report["base_period"],
                target_period=report["target_period"], status="checked" if report["status"] == "checked" else report["verdict"],
                conclusions=conclusions, fact_card=card,
            )
        if not allowed:
            body = "没有可复核的两期读数，暂不提供量化结论。请检查比较期和核验依据。"
        elif report["evidence_status"] == "observation_only":
            body = allowed[0]["text"]
        report["summary_markdown"] = body
    report["governed_markdown"] = report["summary_markdown"]
    if report.get("attribution_tree"):
        report["attribution_tree"]["summary_markdown"] = report["summary_markdown"]
        if report["evidence_status"] == "observation_only":
            report["attribution_tree"]["factor_decomposition"] = {"performed": False, "factors": []}
            report["attribution_tree"]["dimension_breakdowns"] = []
    report["presentation_hash"] = content_hash(canonical_json([allowed, report["summary_markdown"]]))
