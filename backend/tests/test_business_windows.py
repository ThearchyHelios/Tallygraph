"""Use a published period total through replay, scheduling and investigation."""
from datetime import datetime, timezone

import pytest

from app.db.base import SessionLocal
from app.db.models_monitoring import MetricWatch
from app.monitoring.store import transition_watch_state
from app.monitoring.worker import execute_watch_check
from tests.test_modeling_onboarding import iso_env  # noqa: F401
from tests.test_measure_journeys import workspace, fields, api


@pytest.mark.parametrize("grain,start,end,cutoff,amounts", [
    ("month", "2026-04", "2026-05", "2026-06-01", [48, 40]),
    ("week", "2026-04-27", "2026-05-25", "2026-06-01", [36, 4]),
])
async def test_period_watch(iso_env, grain, start, end, cutoff, amounts):
    _, client, _ = iso_env
    path = await workspace(client, "门店结算")
    info = await api(client, "PUT", path + "/field-mappings", json={**fields("sum", "元"), "metric_grain": grain})
    metric, = [c for c in info["candidates"] if c["kind"] == "metric"]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": info["revision"], "selected_candidate_keys": [key], "request_id": "finance-watch",
    })
    mon = "/api/monitoring"
    report = await api(client, "POST", mon + "/checks?background=false", json={
        "metric_key": key, "mode": "diagnose", "scope": {}, "base_period": start,
        "target_period": end, "investigation_mode": "deterministic",
    })
    assert [report["base_value"], report["target_value"]] == amounts
    rid = report["diagnosis_run_id"]
    cfg = (await api(client, "GET", f"{mon}/checks/{rid}/watch-draft"))["draft_config"]
    assert cfg["grain"] == grain and cfg["rule"]["change_unit"] == "abs"
    assert cfg["baseline"]["kind"] == "previous_period"
    assert cfg["schedule"]["cron"] == ("0 8 1 * *" if grain == "month" else "0 8 * * 1")
    cfg["monitoring_target"]["mode"] = "both"
    cfg["rule"]["consecutive"] = 1
    cfg["budget"].update(max_queries=32, investigation_mode="deterministic", max_llm_calls=0)
    draft = await api(client, "POST", mon + "/watches", json={
        "metric_key": key, "name": "结算跟踪", "draft_config": cfg, "from_check_run_id": rid,
    })
    wid = draft["id"]
    watch = f"{mon}/watches/{wid}"
    await api(client, "POST", watch + "/versions", json={"expected_revision": draft["revision"]})
    replay = await api(client, "POST", watch + "/replay", json={
        "start_period": start, "end_period": end, "version": 1,
    })
    assert replay["overall_replay"]["missing_data_count"] == (3 if grain == "week" else 0)
    assert replay["missing_data_count"] == (10 if grain == "week" else 0)
    assert replay["subject_count"] == 2
    assert replay["triggered_dates"] == [end], replay["daily_details"]
    now = datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc)
    async with SessionLocal() as session:
        row = await session.get(MetricWatch, wid)
        await transition_watch_state(session, watch_id=wid, expected_revision=row.revision,
                                     target_state="shadow", version=1, reason="测试", now=now)
        result = await execute_watch_check(session, watch_id=wid, as_of_dt=now)
    assert result["period"] == end and result["status"] == "breached", result.get("rule_eval")
    assert len(result["subject_results"]) == 2
    result = result["overall_result"]
    assert result["diagnosis_run_id"], result["observation"]
    final = await api(client, "GET", mon + "/checks/" + result["diagnosis_run_id"])
    assert final["target_value"] == amounts[-1] and final["trust_level"] == "verified_trusted"
    revised = await api(client, "POST", path + "/reimport-v2", json={
        "candidate_key": key, "title": "客户运营说明",
        "raw_text": "活跃会员人数按天去重，客户归属按登记日统计。其他费用分母按天去重。",
    })
    assert not {f["field"] for item in revised["diff_items"] for f in item["fields"]} & {
        "capacity_dedup_rule", "deduction_date_rule"}


def test_revision_only_applies_to_explicit_operands():
    from app.modeling.maintenance import _extract_v2_rules_from_text as extract
    assert extract("活跃会员人数按天去重，客户归属按登记日统计。") == {}
    assert extract("冲销按登记日。扣减按发生日。") == {}
    assert extract("分母不按天去重。") == {}
    assert extract("冲销按登记日。分母按天去重。") == {
        "deduction_date_rule": "registration_date", "capacity_dedup_rule": "distinct_day_capacity"}
    assert extract("报废按登记日，理论产能按天去重。") == {
        "deduction_date_rule": "registration_date", "capacity_dedup_rule": "distinct_day_capacity"}


def test_missing_month_and_yoy_do_not_pick_an_unrelated_observation():
    from app.monitoring.policy import SeriesPoint, evaluate_observation_point
    args = dict(grain="month", unit="元", target_period="2026-05", target_value=12,
                history=[SeriesPoint(period="2025-05", value=15), SeriesPoint(period="2026-03", value=4)],
                rule_config={"direction": "down", "change_unit": "abs", "threshold_delta": 1})
    prev = evaluate_observation_point(**args, baseline_config={"kind": "previous_period"})
    assert prev.gate_status == "insufficient_history"
    yoy = evaluate_observation_point(**args, baseline_config={"kind": "yoy_same_period"})
    assert yoy.expected_value == 15 and yoy.actual_base_period == "2025-05"


@pytest.mark.parametrize("grain,start,end,expected", [
    ("month", "2026-04", "2026-05", [400, 80]),
    ("week", "2026-04-27", "2026-05-25", [128.57, 18.18]),
])
async def test_ratio_of_totals_over_complete_period(iso_env, grain, start, end, expected):
    _, client, _ = iso_env
    path = await workspace(client, "网点目标达成率")
    roles = dict(fields("ratio", "%"), metric_grain=grain, denominator_column="weight_qty",
                 denominator_is_capacity_ceiling=False, ratio_policy="unbounded")
    refs = [{"period": p, "expected_value": v} for p, v in zip([start, end], expected)]
    await api(client, "POST", path + "/documents", json={
        "title": "独立对比", "doc_role": "reference_answer", "raw_text": "试算核对",
        "structured_tables": [{"sheet": "汇总", "columns": list(refs[0]), "rows": refs}],
    })
    detail = await api(client, "PUT", path + "/field-mappings", json=roles)
    metric, = [c for c in detail["candidates"] if c["kind"] == "metric"]
    assert metric["verification_status"] == "verified", str(metric["verification_report"])[:1500]
    key = metric["candidate_key"]
    await api(client, "POST", path + "/publish", json={
        "expected_revision": detail["revision"], "selected_candidate_keys": [key],
        "request_id": "retail-" + grain,
    })
    result = await api(client, "POST", "/api/monitoring/checks?background=false", json={
        "metric_key": key, "mode": "diagnose", "scope": {}, "base_period": start,
        "target_period": end, "investigation_mode": "deterministic",
    })
    assert [result["base_value"], result["target_value"]] == pytest.approx(expected, abs=0.005)
    assert result["trust_level"] == "verified_trusted"
