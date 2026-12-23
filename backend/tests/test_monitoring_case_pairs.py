"""Pair live investigation runs over one seal. Hold labels outside the execution environment."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.test_monitoring_case_search import act, approve, draft_case, later_run  # noqa: F401
from tests.test_monitoring_cases import ROUTE, reviewed_source, submit, watch_case  # noqa: F401


async def investigated(client, run, previous=None):
    from app.monitoring.investigations import advance

    response = await submit(client, f"/checks/{run}/investigations", dict(
        expected_revision=1, mode="deterministic", manual=True, previous_id=previous,
        budget={"max_llm_calls": 0, "max_queries": 4},
    ), "on" if previous else "off")
    assert response.status_code == 202, response.text
    job = response.json()["id"]
    for _ in range(12):
        if not await advance(job):
            break
    finished = await client.get(ROUTE + f"/investigations/{job}")
    assert finished.is_success, finished.text
    result = finished.json()
    assert result["state"] in ("limited", "completed"), result["stop_reason"]
    assert result["usage"]["llm_calls"] == 0
    assert result["hypotheses"] and not any(x["confirmed"] for x in result["hypotheses"])
    return result


async def test_paired_investigations_and_live_retirement(draft_case, monkeypatch):
    _, admin, author, _, draft = draft_case
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    monkeypatch.delenv("AGENTLAB_INVESTIGATION_MODEL", raising=False)
    approved = await approve(admin, author, draft)
    run = await later_run(author, draft["source"])
    monkeypatch.setenv("AGENTLAB_CASE_RETRIEVAL", "0")
    off = await investigated(author, run)
    monkeypatch.setenv("AGENTLAB_CASE_RETRIEVAL", "1")
    on = await investigated(author, run, off["id"])
    assert [s["tool"] for s in off["steps"]][:2] == ["verify_metric", "verify_factors"]
    assert [s["tool"] for s in on["steps"]][:4] == [
        "verify_metric", "recommend_methods", "drill_dimension", "inspect_events"]
    assert {s["tool"] for s in off["steps"]} == {s["tool"] for s in on["steps"]} - {"recommend_methods"}
    assert not off["method_suggestions"] and on["method_suggestions"][0]["case_id"] == approved["case_id"]
    assert "PRIVATE_REVIEW_NOTE" not in json.dumps(on, ensure_ascii=False)
    assert on["steps"][0]["output"]["checked_values"] == off["steps"][0]["output"]["checked_values"]
    assert (await act(admin, approved, "retire")).is_success
    after = (await author.get(ROUTE + "/investigations/" + on["id"])).json()
    assert not after["method_suggestions"] and after["steps"] == on["steps"]
    from app.monitoring.case_evaluation import Assessment, score_pairs
    # The synthetic input changes the within-object composition. No event is added for this period.
    result = score_pairs([(off, on)], {run: Assessment(confirmed=("structure",))})
    assert result["pairs"] == 1 and result["on"]["labeled"] == 1
    assert result["on"]["review_seconds"] is None
    assert result["on"]["queries"] == result["off"]["queries"] == on["usage"]["source_requests"]
    if out := os.getenv("AGENTLAB_CASE_PAIR_OUT"):
        Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


def trial(run, on, category="", *, claimed=False):
    return {
        "id": run + str(on), "previous_id": run + "False" if on else None, "current": True,
        "run_id": run, "state": "limited", "budget": {"max_source_requests": 2},
        "comparison": {"as_of_utc": "2026-01-02T12:00:00Z"}, "question": "", "mode": "deterministic",
        "usage": {"source_requests": 1 + int(on), "llm_calls": 0}, "method_suggestions": [],
        "steps": [{"tool": "verify_metric", "output": {"checked_values": [0]}}]
                 + ([{"tool": "recommend_methods"}] if on else []),
        "hypotheses": [{"category": category, "confirmed": claimed, "gaps": ["缺少对照组"],
                        "status": "supported" if category else "unknown", "support": [1] if category else []}],
    }


def test_misses_unknowns_unlabelled_and_invalid_pairs():
    from app.monitoring.case_evaluation import Assessment, score_pairs

    pairs = [
        (trial("a", False), trial("a", True, "event")),
        (trial("b", False, "data"), trial("b", True, "event")),
        (trial("c", False), trial("c", True, claimed=True)),
        (trial("d", False), trial("d", True)),
    ]
    verdict = score_pairs(pairs, {"a": Assessment(("event", "structure"), (18, 12)),
                                  "b": Assessment(("data",)), "c": Assessment(())})
    assert verdict["pairs"] == 4 and verdict["helped"] == 1 and verdict["harmed"] == 2
    assert verdict["on"]["labeled"] == 2 and verdict["on"]["top3_hits"] == 1
    assert verdict["off"]["unknown_preserved"] == 1 and verdict["on"]["unknown_preserved"] == 0
    assert verdict["on"]["wrong_first"] == 1 and verdict["off"]["wrong_first"] == 0
    assert verdict["off"]["review_seconds"] == 18 and verdict["on"]["review_seconds"] == 12
    assert verdict["on"]["unlabelled"] == 1 and verdict["on"]["causes"] == 3
    with pytest.raises(ValueError):
        score_pairs([*pairs, pairs[0]], {})
    for change in ({"budget": {"max_source_requests": 3}}, {"mode": "ai_assisted"},
                   {"comparison": {"as_of_utc": "2026-01-01T00:00:00Z"}}, {"current": False}):
        with pytest.raises(ValueError):
            score_pairs([(pairs[0][0], {**pairs[0][1], **change})], {})


def test_wrong_first_is_harmful_even_with_the_same_top_three_hit():
    from app.monitoring.case_evaluation import Assessment, score_pairs

    # A method can lower the priority of the only relevant check even when it stays in the top three.
    def ranked(run, enabled, categories):
        job = trial(run, enabled)
        job["hypotheses"] = [trial(run, enabled, category)["hypotheses"][0] for category in categories]
        return job

    def compare(before, after, confirmed=("event",)):
        return score_pairs([(ranked("order", False, before), ranked("order", True, after))],
                           {"order": Assessment(confirmed)})

    dropped = compare(["event"], ["structure", "event"])
    assert dropped["off"]["top3_hits"] == dropped["on"]["top3_hits"] == 1
    assert dropped["harmed"] == 1 and dropped["unchanged"] == 0
    assert dropped["legacy_changes"]["unchanged"] == 1
    assert dropped["records"][0]["changes"]["first_choice"] == "harmed"
    assert dropped["records"][0]["outcome"] == "harmed"
    assert compare(["structure", "event"], ["event", "structure"])["helped"] == 1
    assert compare(["event"], ["event", "structure"])["harmed"] == 1
    assert compare(["event"], ["event", "structure"], ("event", "structure"))["helped"] == 1
    assert compare(["event"], ["event", "event"])["unchanged"] == 1
    assert compare([], ["data"])["harmed"] == 1
    assert compare([], ["data"], None)["records"][0]["outcome"] == "unlabelled"
