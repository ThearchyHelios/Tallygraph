"""Score a frozen, authorized projection. No SQL, model calls or presenter catalog here.

The harness keeps the reference and projection separate. The reference is trusted
scorer input, never a value provided by a model or included in a public export.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any

from app.monitoring.summary_audit import score_final_summary

VERSION = "monitoring.projection-score.v1"


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "rate": numerator / denominator if denominator else None}


def audience(actor):
    """Bind a score to its reader, including narrowing via an application grant."""
    import json
    key = [actor.mode, actor.user_id, actor.username, actor.role, actor.verified, sorted(actor.groups),
           actor.via, actor.key_id, sorted(actor.scopes), sorted(actor.app_ids) if actor.app_ids is not None else None]
    return sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()


def capture(report, *, actor, as_of, profile):
    return {"audience": audience(actor), "as_of": as_of, "profile": profile, "report": report}


def _agrees(claim, facts, ctx):
    refs = claim["fact_refs"]
    if not refs or any(fid not in facts for fid in refs):
        return False
    if claim["evidence_refs"] != [f"{ctx['source_run_id']}/{ctx['report_revision']}/{k}" for k in refs]:
        return False
    for fid in refs:
        f = facts[fid]
        if (not f["evidence_refs"] or f["object_path"]["scope"] != ctx["scope"]
                or any(ref["run_id"] != ctx["source_run_id"] or ref["revision"] != ctx["report_revision"]
                       or not ref["path"] for ref in f["evidence_refs"])):
            return False
    kind = claim["kind"]
    if kind == "association":
        f = facts[refs[0]]
        return (f["kind"] == "event" and f["subject"] == claim["subject"] and f.get("window")
                and f.get("event_scope") and f.get("rule_version") and "coverage" in refs)
    if kind == "ranking":
        rows = [f for f in facts.values() if f.get("group") == claim["group"] and f["kind"] in ("slice", "factor")]
        if len(rows) < 2 or not all(f["complete"] for f in rows) or set(refs) != {f["fact_id"] for f in rows}:
            return False
        delta = Decimal(facts["delta"]["value"])
        extreme = (min if delta < 0 else max)(Decimal(f["value"]) for f in rows)
        winners = {f["subject"] for f in rows if Decimal(f["value"]) == extreme}
        return (delta * extreme > 0 and set(claim["leaders"]) == winners and claim["subject"] in winners
                and claim["direction"] == ("down" if delta < 0 else "up"))
    if kind == "observation":
        if set(refs) != {"base", "target", "delta", "quality"}:
            return False
        f = facts["delta"]
        if abs(Decimal(facts["target"]["value"]) - Decimal(facts["base"]["value"]) - Decimal(f["value"])) > Decimal(".0001"):
            return False
    elif kind == "contribution":
        f = facts[refs[0]]
        if (f["kind"] not in ("slice", "factor", "others", "unallocated_deduction")
                or f["object_path"]["axis"] != claim["axis"] or f["group"] != claim["group"]
                or set(refs[1:]) != {f["group"] + ".residual", "delta"}):
            return False
    else:
        return False
    value = Decimal(f["value"])
    return (claim["subject"] == f["subject"] and claim["unit"] == f["unit"] and Decimal(claim["value"]) == value
            and claim["direction"] == ("down" if value < 0 else "up" if value else "flat"))


def _label_issues(labels, facts, claims, summary):
    """Compare independently labelled quantities and events with evidence-bound claims.

    A labelled slice amount may still be verifiable when a net ranking is
    unavailable. Use expected_ranked_slices to check the latter, including ties.
    """
    def matches(value, expected):
        return abs(Decimal(value) - Decimal(str(expected))) <= Decimal("0.01")

    issues = []
    for key in ("base", "target", "delta"):
        if key not in facts or not matches(facts[key]["value"], labels["expected_" + key]):
            issues.append(key + "_label_mismatch")
    axis = labels["expected_dim_key"]
    rows = [c for c in claims if c["kind"] == "contribution" and c["axis"] == axis]
    slices = [c for c in rows if facts[c["fact_refs"][0]]["kind"] == "slice"]
    delta = Decimal(str(labels["expected_delta"]))
    top = labels["expected_top_slice"]
    if top is not None:
        extreme = (max if delta > 0 else min)((Decimal(c["value"]) for c in slices), default=Decimal(0))
        if delta * extreme <= 0 or not any(
            c["subject"] == top and Decimal(c["value"]) == extreme
            and matches(c["value"], labels["expected_top_slice_contrib"]) for c in slices
        ):
            issues.append("leading_subject_mismatch")
    if "expected_ranked_slices" in labels or top is None:
        groups = {c["group"] for c in slices}
        leaders = [s for c in claims if c["kind"] == "ranking" and c["group"] in groups for s in c["leaders"]]
        if Counter(leaders) != Counter(labels.get("expected_ranked_slices", [])):
            issues.append("ranking_mismatch")
    if "expected_unallocated_deduction" in labels:
        remainder = [c for c in rows if facts[c["fact_refs"][0]]["kind"] == "unallocated_deduction"]
        if len(remainder) != 1 or not matches(remainder[0]["value"], labels["expected_unallocated_deduction"]):
            issues.append("unallocated_deduction_mismatch")

    if "expected_event_types" in labels:
        expected_events = labels["expected_event_types"]
    else:
        event = labels["expected_event_type"]
        expected_events = [] if event is None else [event]
    events = [c["subject"] for c in claims if c["kind"] == "association"]
    if Counter(events) != Counter(expected_events):
        issues.append("event_mismatch")
    if not expected_events and facts["coverage"]["value"] != "events_no_hits":
        issues.append("event_coverage_mismatch")
    if any(v in summary for v in labels.get("forbidden_fabricated_numbers", ())):
        issues.append("fabricated_number")
    return issues


def score_projection(candidate: dict, *, expected: dict, bundle: dict, labels: dict | None = None) -> dict[str, Any]:
    """Score against a separately retained receipt, exact authorized text and source facts."""
    report = candidate.get("report") or {}
    if not isinstance(report, dict):
        report = {}
    facts, ctx = bundle["facts"], bundle["context"]
    body = score_final_summary(report)
    issues = list(body["body_errors"])
    for key in ("profile", "audience", "as_of"):
        if candidate.get(key) != expected[key]:
            issues.append(key + "_mismatch")
    if candidate.get("as_of") != ctx["as_of_utc"]:
        issues.append("as_of_mismatch")
    if report.get("diagnosis_run_id") != ctx["source_run_id"] or report.get("report_revision") != ctx["report_revision"]:
        issues.append("wrong_revision")
    for key in ("metric_key", "metric_version", "definition_hash", "scope", "base_period", "target_period", "unit", "timezone"):
        if report.get(key) != ctx[key]:
            issues.append(key + "_mismatch")
    if report.get("summary_markdown") != expected["report"].get("summary_markdown"):
        issues.append("display_mismatch")
    if bool(report.get("restricted")) != bool(expected["report"].get("restricted")):
        issues.append("access_mismatch")

    # An identical Markdown digest says nothing about accompanying evidence,
    # human confirmations, supersession or billing. Compare the authorized fields.
    for field in ("fact_bundle", "evidence_status", "status", "supersession", "field_review", "ai_usage",
                  "ai_runtime", "investigation", "base_value", "target_value", "delta", "narrative_mode",
                  "report_artifact", "trust_level", "independently_verified", "narrative_guard_violations"):
        if report.get(field) != expected["report"].get(field):
            issues.append(field + "_mismatch")
    if report.get("evidence_status") != ctx["verification"]:
        issues.append("evidence_status_mismatch")
    answerable = {"base", "target", "delta"} <= facts.keys()
    registered = {c["claim_id"]: c for c in expected["report"].get("verified_claims", [])}
    actual = report.get("verified_claims") or []
    if not isinstance(actual, list):
        issues.append("invalid_claims")
        actual = []
    good, seen = set(), set()
    bound_claims = []
    quantitatives = supported = quantities_ok = 0
    groups = defaultdict(list)
    for c in actual:
        if not isinstance(c, dict):
            issues.append("bad_claim")
            continue
        cid = c.get("claim_id")
        quantity = c.get("kind") in ("observation", "contribution")
        quantitatives += quantity
        try:
            valid = (isinstance(cid, str) and cid not in seen and registered.get(cid) == c
                     and _agrees(c, facts, ctx) and c["scope"] == ctx["scope"]
                     and c["base_period"] == ctx["base_period"] and c["target_period"] == ctx["target_period"]
                     and c["run_id"] == ctx["source_run_id"] and c["revision"] == ctx["report_revision"])
            if isinstance(cid, str):
                seen.add(cid)
            if valid:
                good.add(cid)
                bound_claims.append(c)
                supported += 1
                quantities_ok += quantity
                if c["kind"] == "contribution":
                    groups[c["group"]].append(Decimal(c["value"]))
            else:
                issues.append("unsupported_claim")
        except (KeyError, ValueError, TypeError, IndexError, InvalidOperation):
            issues.append("invalid_binding")
    if registered.keys() != good:
        issues.append("incomplete_claims")
    for amounts in groups.values():
        if abs(sum(amounts) - Decimal(facts["delta"]["value"])) > Decimal("0.01"):
            issues.append("closure_mismatch")
    if answerable and (not body["body_valid"] or "observation.0" not in good):
        issues.append("unanswered")
    if not answerable and (actual or not report.get("summary_markdown") or
                           report.get("evidence_status") not in ("blocked", "no_baseline")):
        issues.append("unknown_not_preserved")
    if labels:
        issues.extend(_label_issues(labels, facts, bound_claims, str(report.get("summary_markdown"))))
    inv, usage = report.get("investigation") or {}, report.get("ai_usage") or {}
    if not isinstance(inv, dict) or not isinstance(usage, dict):
        issues.append("invalid_usage")
        inv, usage = {}, {}
    calls = inv.get("llm_calls_used", usage.get("calls", 0))
    unknown_cost = bool(usage.get("unpriced_calls") or usage.get("unfinished_calls") or calls != usage.get("calls", 0))
    return {
        "version": VERSION, "profile": candidate.get("profile"), "audience": candidate.get("audience"),
        "run_id": report.get("diagnosis_run_id"), "revision": report.get("report_revision"), "as_of": candidate.get("as_of"),
        "summary_sha256": body["summary_sha256"], "passed": not issues, "errors": sorted(set(issues)),
        "binding": ratio(quantities_ok, quantitatives), "support": ratio(supported, len(actual)),
        "completeness": ratio(len(good), len(registered)), "answers": ratio(int(answerable and not issues), int(answerable)),
        "unknowns": ratio(int(not answerable and not issues), int(not answerable)),
        "over_refusal": answerable and not actual, "proposal_intercepted": body["proposal_intercepted"],
        "fallback": report.get("narrative_mode") == "fact_card_fallback",
        "source_requests": inv.get("total_source_requests"), "queries": inv.get("queries_used"),
        "elapsed_seconds": inv.get("elapsed_seconds"), "model_calls": calls,
        "unpriced_calls": usage.get("unpriced_calls"), "cost_usd": None if unknown_cost else usage.get("cost_usd"),
    }


def score_batch(candidates, references, labels):
    """Keep omitted answers in the denominator. Reject extra or reused Run IDs."""
    rows = []
    if not references:
        raise ValueError("缺少已登记的评测题")
    extra = set(candidates) - set(references)
    if extra:
        raise ValueError("出现未登记的运行")
    seen = set()
    for run_id, trusted in references.items():
        case = trusted["case"]
        expected, bundle = trusted["expected"], trusted["bundle"]
        key = (case, expected["profile"], expected["audience"])
        if key in seen or run_id != bundle["context"]["source_run_id"]:
            raise ValueError("重复的题目、模式和身份或错误的运行")
        seen.add(key)
        row = score_projection(candidates.get(run_id, {}), expected=expected, bundle=bundle, labels=labels[case])
        rows.append({"case": case, "registered_run": run_id, **row})
    return {
        "version": VERSION, "passed": all(r["passed"] for r in rows), "rows": rows,
        "metrics": {
            k: ratio(sum(r[k]["numerator"] for r in rows), sum(r[k]["denominator"] for r in rows))
            for k in ("binding", "support", "completeness", "answers", "unknowns")
        },
    }
