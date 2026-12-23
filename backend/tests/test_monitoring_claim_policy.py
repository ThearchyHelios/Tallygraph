from copy import deepcopy
from decimal import Decimal

import pytest

from app.core.artifact_store import load
from tests.test_monitoring_facts import diagnosis
from tests.test_watch_context import watch_source  # noqa: F401


@pytest.mark.asyncio
async def test_claim_denies_swapped_subjects_and_unconfirmed_causes(watch_source):
    _, client, _, key = watch_source
    report = await diagnosis(client, key)
    claims = report["verified_claims"]
    from app.monitoring.claim_policy import rejection
    night, day = (next(c for c in claims if c["kind"] == "contribution" and c["subject"] == member)
                  for member in ("NIGHT", "DAY"))
    rank = next(c for c in claims if c["kind"] == "ranking" and c["subject"] == "NIGHT")
    assert Decimal(night["value"]) == Decimal("-8.8889") and night["unit"] == "pp"
    assert "下降" in rank["text"] and "NIGHT" in rank["text"] and len(rank["fact_refs"]) == 2
    assert all(rejection(c, claims) is None for c in claims)
    assert any(c["kind"] == "association" and "同期" in c["text"] for c in claims)
    for item, changes, code in [
        (night, {"value": day["value"]}, "subject_value_mismatch"),
        (night, {"unit": "percent"}, "unit_mismatch"),
        (night, {"direction": "up"}, "direction_mismatch"),
        (night, {"base_period": night["target_period"]}, "period_mismatch"),
        (night, {"fact_refs": day["fact_refs"]}, "unknown_ref"),
        (night, {"evidence_refs": day["evidence_refs"]}, "unknown_ref"),
        (night, {"scope": {"factory_code": "F02"}}, "scope_mismatch"),
        (night, {"revision": 3}, "revision_conflict"),
        (rank, {"subject": "DAY"}, "rank_mismatch"),
        (rank, {"kind": "confirmed_reason"}, "unconfirmed_cause"),
        (night, {"text": "现场证实设备故障导致下降"}, "unbound_claim"),
    ]:
        assert rejection(item | changes, claims) == code
    assert report["summary_markdown"] == report["governed_markdown"]
    assert load(report["report_artifact"])["verified_claims"] == claims


@pytest.mark.asyncio
async def test_observation_only_reports_do_not_claim_a_decomposition(watch_source):
    _, client, _, key = watch_source
    report = await diagnosis(client, key, reconcile_spec=None)
    assert report["evidence_status"] == "observation_only"
    assert report["conclusions"]["quantified_contributions"] == []
    assert {c["kind"] for c in report["verified_claims"]} == {"observation"}
    assert "仅供观察" in report["summary_markdown"] and "62.22%" in report["summary_markdown"]
    assert "量化贡献" not in report["summary_markdown"]
    assert report["attribution_tree"]["summary_markdown"] == report["summary_markdown"]


@pytest.mark.asyncio
async def test_equal_and_offset_contributions_and_unknown_coverage(watch_source):
    _, client, _, key = watch_source
    report = await diagnosis(client, key)
    from app.monitoring.claim_policy import rankings
    facts = deepcopy(load(report["fact_bundle"])["facts"])
    a, b = (next(f for f in facts.values() if f["kind"] == "slice" and f["subject"] == member)
            for member in ("NIGHT", "DAY"))
    a["value"] = b["value"] = "-5"
    rank = next(x for x in rankings(facts) if x["group"] == a["group"])
    assert set(rank["leaders"]) == {"NIGHT", "DAY"} and "并列" in rank["text"]
    a["value"], b["value"] = "-12", "2"
    rank = next(x for x in rankings(facts) if x["group"] == a["group"])
    assert rank["leaders"] == ["NIGHT"]
    b["complete"] = False
    assert not any(x["group"] == a["group"] for x in rankings(facts))
    facts["delta"]["value"] = "0"
    assert not list(rankings(facts))


@pytest.mark.asyncio
async def test_new_gross_labels_keep_the_old_sealed_claim_catalog_readable(watch_source):
    from app.monitoring.claim_policy import catalog, PREVIOUS_VERSION, VERSION
    from app.monitoring.fact_bundle import resolve_facts

    session, client, _, key = watch_source
    report = await diagnosis(client, key)
    assert report["claim_policy"] == VERSION
    bundle = await resolve_facts(session, load(report["report_artifact"]), run_id=report["diagnosis_run_id"])
    # Persisted fact keys are canonicalized, and the in-memory builder uses insertion order.
    assert {c["claim_id"]: c for c in catalog(report, bundle)} == {
        c["claim_id"]: c for c in report["verified_claims"]
    }
    for fact in bundle["facts"].values():
        if fact["kind"] == "slice":
            fact.update(basis="gross_output_before_unallocated_deduction", complete=False)
    previous = catalog({**report, "claim_policy": PREVIOUS_VERSION}, bundle)
    current = catalog(report, bundle)
    night = next(c for c in previous if c["subject"] == "NIGHT")
    assert night["template_key"] == "monitoring.claims.v1.contribution"
    assert "扣减前产出" not in night["text"]
    assert "扣减前产出" in next(c for c in current if c["subject"] == "NIGHT")["text"]
    assert not any(c["claim_id"].startswith("ranking.dimension.") for c in previous + current)
