"""Paired positive and negative controls for the offline evaluator."""
from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest

from app.api import deps
from app.core.artifact_store import load
from app.monitoring.projection_evaluation import capture, score_batch, score_projection
from tests import test_watch_context
from tests.test_monitoring_facts import diagnosis

watch_source = test_watch_context.watch_source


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


async def labeled_score(client, sealed, labels):
    """Bind hidden answers to a read-back of the sealed diagnosis."""
    bundle = load(sealed["fact_bundle"])
    receipt = capture(sealed, actor=deps.current_principal(), as_of=bundle["context"]["as_of_utc"], profile="deterministic")
    delivered = {**receipt, "report": (await client.get("checks/" + sealed["diagnosis_run_id"])).json()}

    def score(**overrides):
        return score_projection(delivered, expected=receipt, bundle=bundle, labels={**labels, **overrides})

    return score


@pytest.mark.asyncio
@pytest.mark.parametrize("rising,events", [(True, ["UNPLANNED_STOP", "MAINTENANCE"]), (False, [])])
async def test_independent_labels_follow_direction_and_all_observed_events(watch_source, tmp_path, rising, events):
    """Recompute from controlled source rows, then score the actual delivered report."""
    _, client, _, key = watch_source
    if rising:
        with closing(sqlite3.connect(tmp_path / "sealed-source.db")) as db, db:
            # Gross 68 + 66 -> 70 + 82, same 4 scrapped and capacity 180.
            db.execute("""UPDATE mfg_shift_prod SET gross_qty = CASE shift_code WHEN 'DAY' THEN 70 ELSE 82 END
                          WHERE prod_date='2026-11-30' AND factory_code='F01' AND line_code='L01'""")
            db.execute("""INSERT INTO mfg_line_events VALUES
                          ('M1', '2026-11-30 11:00:00+08:00', 'F01', 'L01', 'MAINTENANCE', 10, '设备维护')""")
    line = "L01" if rising else "L02"
    sealed = await diagnosis(client, key, scope={"factory_code": "F01", "line_code": line})
    labels = {
        "expected_base": 72.22 if rising else 74.44, "expected_target": 82.22 if rising else 67.78,
        "expected_delta": 10.00 if rising else -6.67, "expected_dim_key": "shift_code",
        "expected_top_slice": "NIGHT", "expected_top_slice_contrib": 8.89 if rising else -4.44,
        "expected_event_types": list(reversed(events)), "forbidden_fabricated_numbers": [],
    }

    score = await labeled_score(client, sealed, labels)
    result = score()
    assert result["passed"], result["errors"]
    assert "leading_subject_mismatch" in score(expected_top_slice="DAY",
                                                expected_top_slice_contrib=1.11 if rising else -2.22)["errors"]
    assert "event_mismatch" in score(expected_event_types=[*events, "POWER_FAULT"])["errors"]
    if rising:
        assert "event_mismatch" in score(expected_event_types=events[:1])["errors"]
        assert "event_mismatch" in score(expected_event_types=[*events, events[0]])["errors"]
    else:
        unchecked = await diagnosis(client, key, scope={"factory_code": "F01", "line_code": line}, mode="check")
        no_search = await labeled_score(client, unchecked, labels)
        assert "event_coverage_mismatch" in no_search(expected_top_slice=None)["errors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["tie", "flat", "unallocated"])
async def test_labeled_slice_totals_and_eligibility_are_independent(watch_source, tmp_path, scenario):
    _, client, _, key = watch_source
    spec = deepcopy(test_watch_context.MFG_RECONCILE_SPEC)
    with closing(sqlite3.connect(tmp_path / "sealed-source.db")) as db, db:
        if scenario == "unallocated":
            db.execute("""UPDATE mfg_scrap_log SET scrap_qty=4
                          WHERE prod_date='2026-11-30' AND factory_code='F01' AND line_code='L01'""")
            db.execute("""CREATE VIEW daily_scrap AS SELECT prod_date, factory_code, line_code,
                          SUM(scrap_qty) AS scrap_qty FROM mfg_scrap_log GROUP BY prod_date,factory_code,line_code""")
            spec["deduction_table"] = "daily_scrap"
            spec["deduction_scope_columns"].pop("shift_code")
        else:
            # Both slices either lose 9 units (5pp each) or stay at the baseline.
            loss = 9 if scenario == "tie" else 0
            db.execute("""UPDATE mfg_shift_prod SET gross_qty = CASE shift_code WHEN 'DAY' THEN 68 ELSE 66 END - ?
                          WHERE prod_date='2026-11-30' AND factory_code='F01' AND line_code='L01'""", (loss,))
    sealed = await diagnosis(client, key, reconcile_spec=spec)
    labels = {
        "tie": dict(expected_delta=-10, expected_target=62.22, expected_top_slice="NIGHT",
                    expected_top_slice_contrib=-5, expected_ranked_slices=["NIGHT", "DAY"]),
        "flat": dict(expected_delta=0, expected_target=72.22, expected_top_slice=None, expected_ranked_slices=[]),
        "unallocated": dict(expected_delta=-12.22, expected_target=60, expected_top_slice="NIGHT",
                            expected_top_slice_contrib=-8.89, expected_ranked_slices=[],
                            expected_unallocated_deduction=-2.22),
    }[scenario]
    score = await labeled_score(client, sealed, {
        "expected_base": 72.22, "expected_dim_key": "shift_code", "expected_event_type": "UNPLANNED_STOP",
        **labels,
    })
    result = score()
    assert result["passed"], result["errors"]
    assert "ranking_mismatch" in score(expected_ranked_slices=["NIGHT"])["errors"]
    if scenario == "flat":
        assert "leading_subject_mismatch" in score(expected_top_slice="NIGHT", expected_top_slice_contrib=0)["errors"]
    if scenario == "unallocated":
        assert "unallocated_deduction_mismatch" in score(expected_unallocated_deduction=0)["errors"]
