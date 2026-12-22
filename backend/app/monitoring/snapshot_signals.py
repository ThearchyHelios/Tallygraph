"""Project sealed reports onto a closed vocabulary of operational facts.

No report text, identifiers, model values or arbitrary field names belong in
the diagnostic extension. A report can contribute to several distinct facts.
"""
from __future__ import annotations

from typing import Any


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def event_stage(report: dict[str, Any]) -> dict[str, Any]:
    stages = _mapping(_mapping(report.get("attribution_tree")).get("stages"))
    return _mapping(stages.get("l3_topology_events"))


def _events(report: dict[str, Any], summary: dict[str, Any]) -> str:
    stage = event_stage(report)
    card = _mapping(report.get("fact_card"))
    if summary["incomplete_trace_count"] or any(
        section.get(key)
        for section in (card, stage)
        for key in ("event_completeness_issues", "frozen_policy_issues", "unconfirmed_event_rule_bindings",
                    "unverifiable_event_bindings", "partial_observed_events", "event_time_issues")
    ):
        return "events_incomplete"
    if stage.get("performed") is False and not summary["event_count"]:
        return "events_not_run"
    if not stage and report.get("status") in ("checked", "blocked_by_data_quality", "budget_limited"):
        return "events_not_run" if report.get("l0_baseline_status") == "not_run" else "events_unknown"
    windows = stage.get("event_windows_checked")
    coverage = stage.get("event_evidence_completeness")
    associations = _mapping(report.get("conclusions")).get("evidenced_associations")
    if (stage.get("performed") is not True or not isinstance(windows, list) or not windows
            or not isinstance(coverage, list) or not coverage or not isinstance(associations, list)
            or any(_mapping(a).get("kind") not in ("enriched_event", "upstream_cochange") for a in associations)):
        return "events_unknown"
    if any(_mapping(r).get("complete") is not True or _mapping(r).get("status") != "complete"
           or _mapping(r).get("truncated_by") not in (None, "none") for r in coverage):
        return "events_incomplete"
    checked = {
        r["channel_key"] for r in coverage
        if r.get("stage") == "current_window" and isinstance(r.get("channel_key"), str) and r["channel_key"]
    }
    if any(not isinstance(_mapping(w).get("channel_key"), str) or w["channel_key"] not in checked for w in windows):
        return "events_unknown"
    if summary["event_count"]:
        return "events_observed"
    # An association may have been filtered from the report. It is unsafe
    # to translate a missing narrative into a zero-hit query result.
    if stage.get("enriched_events") or stage.get("pruned_background_events") or card.get("related_event_clues"):
        return "events_unknown"
    return "events_no_hits"


def _factors(factors: dict[str, Any]) -> str:
    code = factors.get("status")
    if code == "closed" and factors.get("performed") is True and factors.get("closure_verified") is True:
        return "factors_closed"
    if code in ("no_confirmed_factors", "no_factor_links", "insufficient_factors"):
        return "factors_missing"
    if code in ("unclosed", "stopped_at_parent_unclosed", "stopped_at_parent_non_positive",
                "unclosed_stopped_at_parent", "missing_factor_values", "unsupported_factor_roles"):
        return "factors_unclosed"
    if code in ("factor_scope_unverified", "factor_scope_ambiguous_parent", "factor_scope_restricted",
                "factor_rollup_restricted", "insufficient_authorized_factors"):
        return "factors_restricted"
    if code in ("not_run", "not_applicable"):
        return "factors_not_run"
    return "factors_unknown"


def report_signals(report: dict[str, Any], summary: dict[str, Any]) -> set[str]:
    flags = {_events(report, summary), _factors(_mapping(report.get("factor_decomposition")))}
    inv = _mapping(report.get("investigation"))
    runtime = _mapping(report.get("ai_runtime"))
    usage = _mapping(report.get("ai_usage"))
    planner = inv.get("planner_mode")
    provider = runtime.get("provider_kind")
    mode = inv.get("investigation_mode", runtime.get("mode"))
    if planner == "ai_autonomous_planned":
        flags.add("autonomous_plan")
    elif planner == "ai_planned":
        flags.add("assisted_plan")
    elif planner == "planner_offline_deterministic_fallback":
        flags.add("planner_fallback")
    if mode == "deterministic" and planner == "deterministic" and provider in (None, "deterministic_only"):
        flags.add("deterministic")
    elif provider == "controlled_stub":
        flags.add("controlled_model")
    elif provider == "unconfigured":
        flags.add("model_unconfigured")
    elif provider == "offline":
        flags.add("model_offline")
    elif (provider == "real" and runtime.get("is_real_llm") is True
          and type(usage.get("calls")) is int and usage["calls"] > 0
          and type(usage.get("unfinished_calls")) is int and usage["unfinished_calls"] == 0):
        flags.add("real_call_recorded")
    else:
        flags.add("model_unknown")
    if report.get("narrative_mode") == "fact_card_fallback":
        flags.add("narrative_fallback")
    if report.get("status") == "budget_limited":
        flags.add("budget_limited")
    if inv.get("stop_reason") in ("budget_timeout", "budget_source_requests_exhausted", "budget_queries_exhausted",
                                  "budget_llm_exhausted", "budget_depth_reached"):
        flags.add("budget_stop")
    if report.get("status") == "blocked_by_data_quality":
        flags.add("report_blocked")
    if report.get("status") == "failed":
        flags.add("report_failed")
    if report.get("status") == "checked":
        flags.add("check_only")
    if type(report.get("independently_verified")) is not bool:
        flags.add("verification_unknown")
    elif not report["independently_verified"]:
        flags.add("not_verified")
    else:
        flags.add("verified")
    return flags
