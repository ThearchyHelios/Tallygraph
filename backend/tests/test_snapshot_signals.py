"""Counterexamples from current and pre-coverage diagnosis report schemas."""
import json

import pytest

from app.monitoring import runtime_snapshot as snapshot
from tests.test_snapshot_sampling import NOW, artifact, samples  # noqa: F401


def report(*, factors="closed", checked=True, associations=None, planner="ai_autonomous_planned",
           mode="autonomous", provider="controlled_stub"):
    l3 = {"performed": checked, "event_windows_checked": [{"channel_key": "secret"}],
          "event_evidence_completeness": [
              {"stage": "current_window", "channel_key": "secret", "complete": True, "status": "complete"}],
          "event_completeness_issues": []} if checked else {"performed": False}
    return {
        "status": "completed", "independently_verified": True,
        "factor_decomposition": {"status": factors, "performed": factors == "closed", "closure_verified": factors == "closed"},
        "conclusions": {"evidenced_associations": associations or []},
        "attribution_tree": {"stages": {"l3_topology_events": l3}},
        "investigation": {"planner_mode": planner, "investigation_mode": mode, "stop_reason": "evidence_sufficient"},
        "ai_runtime": {"provider_kind": provider, "is_real_llm": provider == "real", "mode": mode},
        "ai_usage": {"calls": 1, "unfinished_calls": 0}, "narrative_mode": "ai_validated_narrative",
    }


async def _one(session, body):
    artifact(session, "private", NOW, **body)
    await session.commit()
    result = await snapshot.runtime_snapshot(session, 7)
    assert "secret" not in json.dumps(result)
    return result["recent_reports"][0], result["diagnostics"]["report_signals"]


@pytest.mark.parametrize(("kind", "code"), [
    ("empty", "events_no_hits"), ("hit", "events_observed"), ("not_run", "events_not_run"),
    ("unknown", "events_unknown"), ("partial", "events_incomplete"), ("truncated", "events_incomplete"),
    ("policy", "events_incomplete"), ("unmatched", "events_unknown"), ("malformed", "events_unknown"),
])
async def test_event_absence_requires_complete_matched_evidence(samples, kind, code):
    doc = report(checked=kind != "not_run")
    stage = doc["attribution_tree"]["stages"]["l3_topology_events"]
    if kind == "hit":
        doc["conclusions"]["evidenced_associations"] = [
            {"kind": "enriched_event", "rule_version": "secret", "event_window": "secret", "full_object_label": "secret"}]
    if kind == "unknown":
        stage.pop("event_evidence_completeness")
    if kind == "partial":
        doc["fact_card"] = {"event_completeness_issues": []}
        stage["event_completeness_issues"] = [{"secret": "secret"}]
    if kind == "truncated":
        stage["event_evidence_completeness"][0]["complete"] = False
    if kind == "policy":
        doc["fact_card"] = {"frozen_policy_issues": [{"secret": "secret"}]}
    if kind == "unmatched":
        stage["event_windows_checked"].append({"channel_key": "different"})
    if kind == "malformed":
        doc["conclusions"]["evidenced_associations"] = [{"kind": {"secret": True}}]
    _, signals = await _one(samples, doc)
    assert {k: v for k, v in signals.items() if k.startswith("events_")} == {code: 1}


@pytest.mark.parametrize(("factor", "code"), [
    ("closed", "factors_closed"), ("no_confirmed_factors", "factors_missing"),
    ("stopped_at_parent_unclosed", "factors_unclosed"), ("factor_scope_unverified", "factors_restricted"),
    ("insufficient_authorized_factors", "factors_restricted"), ("unknown-secret", "factors_unknown"),
])
async def test_factor_codes_are_observed_and_bounded(samples, factor, code):
    _, signals = await _one(samples, report(factors=factor))
    assert signals[code] == 1


@pytest.mark.parametrize(("mode", "planner", "provider", "expected"), [
    ("deterministic", "deterministic", "deterministic_only", {"deterministic"}),
    ("autonomous", "ai_autonomous_planned", "controlled_stub", {"autonomous_plan", "controlled_model"}),
    ("ai_assisted", "ai_planned", "real", {"assisted_plan", "real_call_recorded"}),
    ("ai_assisted", "planner_offline_deterministic_fallback", "offline", {"planner_fallback", "model_offline"}),
    ("autonomous", "deterministic", "unconfigured", {"model_unconfigured"}),
    ("secret", "secret", "secret", {"model_unknown"}),
])
async def test_model_configuration_planning_and_completion_are_separate(samples, mode, planner, provider, expected):
    doc = report(mode=mode, planner=planner, provider=provider)
    doc["narrative_mode"] = "fact_card_fallback"
    doc["investigation"]["stop_reason"] = "budget_timeout"
    row, signals = await _one(samples, doc)
    assert all(signals[k] == 1 for k in expected | {"narrative_fallback", "budget_stop"})
    assert row["real_model"] is (provider == "real")
    assert ("deterministic" in signals) is (mode == "deterministic")


@pytest.mark.parametrize("usage", [{}, {"calls": 0}, {"calls": True}, {"calls": 1}, {"calls": 1, "unfinished_calls": 1}])
async def test_legacy_flags_without_completed_usage_never_attest_to_real_model(samples, usage):
    doc = report(provider="real")
    doc["ai_usage"] = usage
    row, signals = await _one(samples, doc)
    assert not row["real_model"] and "real_call_recorded" not in signals
    assert signals["model_unknown"] == 1
