"""Paired positive and negative controls for the offline evaluator."""
from copy import deepcopy

import pytest

from app.api import deps
from app.core.artifact_store import load
from app.monitoring.projection_evaluation import capture, score_batch, score_projection
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.asyncio
async def test_no_equal_text_shortcut_and_no_withholding_loophole(watch_source):
    _, client, _, key = watch_source
    sealed = await diagnosis(client, key)
    payload = (await client.get(f"checks/{sealed['diagnosis_run_id']}")).json()
    bundle = load(sealed["fact_bundle"])
    receipt = capture(sealed, actor=deps.current_principal(), as_of=bundle["context"]["as_of_utc"], profile="deterministic")
    candidate = {**receipt, "report": payload}

    def check(sample):
        return score_projection(sample, expected=receipt, bundle=bundle)

    original = check(candidate)
    assert original["passed"], original
    rid = payload["diagnosis_run_id"]
    reference = {rid: {"case": "test", "expected": receipt, "bundle": bundle}}
    missing = score_batch({}, reference, {"test": None})
    assert not missing["passed"] and missing["metrics"]["answers"]["rate"] == 0
    with pytest.raises(ValueError):
        score_batch({"unknown": candidate}, reference, {"test": None})
    private = deepcopy(candidate)
    private["report"].update(restricted=True, narrative_mode="ai_validated_narrative",
                             summary_markdown=payload["verified_claims"][0]["text"])
    private["report"].pop("ai_narrative_structured", None)
    assert score_projection(private, expected=deepcopy(private), bundle=bundle)["passed"]
    assert not check(private)["passed"]
    assert original["answers"]["rate"] == 1 and original["unknowns"]["rate"] is None
    for field in ("audience", "as_of", "profile"):
        result = check({**candidate, field: "other"})
        assert not result["passed"] and original["summary_sha256"] == result["summary_sha256"]
    for field, val in (("report_revision", 2), ("diagnosis_run_id", "other"), ("metric_key", "other"),
                       ("scope", {}), ("summary_markdown", ""), ("summary_markdown", None), ("restricted", True),
                       ("verified_claims", [])):
        damaged = check({**candidate, "report": {**payload, field: val}})
        assert not damaged["passed"] and damaged["answers"]["rate"] == 0
        assert damaged["over_refusal"] == (field == "verified_claims")
    for field, val in (("value", "0"), ("unit", "%"), ("subject", "DAY"), ("fact_refs", ["target"]),
                       ("revision", 2), ("base_period", "tomorrow"), ("evidence_refs", ["another_run/Q1"])):
        modified = deepcopy(candidate)
        claim = next(c for c in modified["report"]["verified_claims"] if c.get("subject") == "NIGHT"
                     and c["kind"] == "contribution")
        claim[field] = val
        assert "unsupported_claim" in check(modified)["errors"]
    # Even matching copies cannot certify an internally inconsistent reference.
    bad = deepcopy(bundle)
    bad["facts"]["delta"]["value"] = "10"
    assert not score_projection(candidate, expected=receipt, bundle=bad)["passed"]


@pytest.mark.asyncio
async def test_explicit_missing_shift_counts_as_unknown_not_answered(watch_source):
    _, client, _, key = watch_source
    sealed = await diagnosis(client, key, base_period="2026-11-12", target_period="2026-11-19")
    bundle = load(sealed["fact_bundle"])
    receipt = capture(sealed, actor=deps.current_principal(), as_of=bundle["context"]["as_of_utc"], profile="deterministic")
    answer = deepcopy(receipt)
    row = score_projection(answer, expected=receipt, bundle=bundle)
    assert row["passed"] and row["unknowns"]["rate"] == 1 and row["answers"]["rate"] is None
    answer["report"].pop("summary_markdown")
    assert not score_projection(answer, expected=receipt, bundle=bundle)["passed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"mode": "check"}, {}, {"reconcile_spec": None}])
async def test_same_text_cannot_hide_changed_evidence_confirmation_or_usage(watch_source, args):
    _, client, _, key = watch_source
    report = await diagnosis(client, key, **args)
    bundle = load(report["fact_bundle"])
    receipt = capture(report, actor=deps.current_principal(), as_of=bundle["context"]["as_of_utc"], profile="deterministic")
    delivered = {**receipt, "report": (await client.get("checks/" + report["diagnosis_run_id"])).json()}
    score = score_projection(delivered, expected=receipt, bundle=bundle)
    assert score["passed"], score
    for field, forged in (("evidence_status", "blocked"), ("fact_bundle", "other"),
                          ("field_review", {"confirmed_reason": {"reason": "伪造确认"}}),
                          ("ai_usage", {"calls": 17}), ("supersession", {"current": False}),
                          ("base_value", 0), ("status", "blocked_by_data_quality")):
        changed = deepcopy(delivered)
        changed["report"][field] = forged
        scored = score_projection(changed, expected=receipt, bundle=bundle)
        assert not scored["passed"] and scored["summary_sha256"] == score["summary_sha256"], field
