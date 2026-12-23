"""Daily reservations share a denominator. Weekly/monthly totals keep every day's quota."""
import pytest

from app.monitoring.investigations import advance
from tests.test_measure_journeys import api, fields, workspace
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("grain,start,end", [
    ("week", "2026-04-06", "2026-05-04"),
    ("month", "2026-04", "2026-05"),
])
async def test_daily_quotas_across_reporting_periods(iso_env, grain, start, end, monkeypatch):
    monkeypatch.setenv("AGENTLAB_MONITORING_INVESTIGATIONS", "1")
    monkeypatch.delenv("AGENTLAB_INVESTIGATION_MODEL", raising=False)
    _, client, _ = iso_env
    # Each branch has 100 slots each day. The first day's 80 bookings at X
    # were reported in two batches, both carrying the same daily quota.
    rows = [
        ("2026-04-06", "A", "X", "x1", 50, 100),
        ("2026-04-06", "A", "X", "x2", 30, 100),
        ("2026-04-07", "A", "X", "x3", 60, 100),
        ("2026-04-06", "A", "Y", "y1", 50, 100),
        ("2026-04-07", "A", "Y", "y2", 50, 100),
        ("2026-05-04", "A", "X", "x4", 60, 100),
        ("2026-05-05", "A", "X", "x5", 20, 100),
        ("2026-05-04", "A", "Y", "y3", 20, 100),
        ("2026-05-05", "A", "Y", "y4", 0, 100),
    ]
    path = await workspace(client, "网点预约率", rows=rows)
    refs = [{"period": start, "expected_value": 60}, {"period": end, "expected_value": 25}]
    await api(client, "POST", path + "/documents", json={
        "title": "独立对比", "doc_role": "reference_answer", "raw_text": "试算核对",
        "structured_tables": [{"sheet": "汇总", "columns": list(refs[0]), "rows": refs}],
    })
    roles = dict(fields("ratio", "%"), metric_grain=grain, denominator_column="weight_qty",
                 denominator_is_capacity_ceiling=True, ratio_policy="share")
    detail = await api(client, "PUT", path + "/field-mappings", json=roles)
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert metric["verification_status"] == "verified", metric["verification_report"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key],
        "request_id": "booking-" + grain,
    })

    async def diagnose(scope):
        return await api(client, "POST", "/api/monitoring/checks?background=false", json={
            "metric_key": key, "mode": "diagnose", "scope": scope, "base_period": start,
            "target_period": end, "investigation_mode": "deterministic", "force_drill": True,
        })

    scoped = await diagnose({"region": "A", "branch": "X"})
    assert (scoped["base_value"], scoped["target_value"]) == (70, 40)
    answer = await api(client, "POST", f"/api/monitoring/checks/{scoped['diagnosis_run_id']}/ask", json={
        "question": "横向对比其他对象", "allow_live_exploration": True,
    })
    peers = next(x for x in answer["live_exploration"] if x["kind"] == "peer_comparison")
    assert {r["object"]: r["value"] for r in peers["peers"]} == {"X": 40, "Y": 10}

    total = await diagnose({})
    assert (total["base_value"], total["target_value"]) == (60, 25)
    branch = next(b for b in total["dimension_breakdowns"] if b["dimension_key"] == "branch")
    assert branch["closure_verified"] and branch["sum_of_slices"] == -35, branch
    assert {r["slice"]: (r["base_value"], r["target_value"], r["base_denominator"])
            for r in branch["top_items"]} == {"X": (70, 40, 200), "Y": (50, 10, 200)}

    # The investigation must reread both complete periods. If only Monday
    # is read on the target week, this flags a spurious data revision.
    init = await api(client, "POST", f"/api/monitoring/checks/{scoped['diagnosis_run_id']}/investigations",
                     headers={"Idempotency-Key": "booking-investigation"},
                     json={"expected_revision": 1, "manual": True})
    assert await advance(init["id"])
    job = await api(client, "GET", f"/api/monitoring/investigations/{init['id']}")
    assert job["steps"] and job["steps"][0]["tool"] == "verify_metric", job.get("stop_reason")
    checked = job["steps"][0]["output"]
    assert not checked.get("stop"), checked
    assert list(map(float, checked["checked_values"])) == [70, 40]
