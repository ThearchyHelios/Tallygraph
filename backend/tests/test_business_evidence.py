"""An answer, an observation, a simulation and a verified alert have different uses."""
from app.semantics.evidence import alert_evidence, answer_evidence, assess


def test_identical_source_evidence_is_not_a_second_computation():
    for report in (True, False):
        answer = answer_evidence(snapshots=2, report=report, review={"verdict": "ok"}, executed=True)
        assert answer["status"] == "sourced" and answer["may_observe"]
        assert not answer["independently_verified"] and not answer["may_alert"] and not answer["may_publish"]
    assert answer_evidence(snapshots=0, report=False, review=None, executed=True)["status"] == "observed"
    for severity, outcome in (("broken", "blocked"), ("degraded", "needs_confirmation")):
        answer = answer_evidence(snapshots=2, report=True, review={"severity": severity}, executed=True)
        assert answer["status"] == outcome and not answer["may_observe"]


def test_simulated_partial_and_blocked_checks_never_authorize_live_use():
    verified = dict(calculated=True, traceable=True, independent=True)
    assert assess("replay", **verified)["may_activate"]
    assert assess("trial", **verified)["may_publish"]
    assert not assess("replay", **verified)["may_publish"]
    assert not assess("answer", **verified)["may_activate"]
    for purpose in ("replay", "trial", "alert", "diagnosis"):
        for restriction in (dict(simulated=True), dict(blocked=True), dict(complete=False), dict(uncertain=True)):
            result = assess(purpose, **verified, **restriction)
            assert not (result["may_activate"] or result["may_alert"] or result["may_publish"])
    assert alert_evidence("verified_trusted")["may_alert"]
    for trust in ("unverified_observational", "blocked_insufficient_data", "", "not_applicable"):
        assert not alert_evidence(trust)["may_alert"]
