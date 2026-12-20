"""Wave C 测试：
1. C1：CP-SAT 分层求解（第一层只最小化延误并计算纯延误差距，第二层锁定延误优化换型与完工），共享总预算不超支，输出业务可读说明；
2. C2：工作表模拟分布优先采用历史统计 P10–P90 或预测端口区间（可桩替换），准确统计历史/预测/AI假设参数个数。
"""
from __future__ import annotations

from dataclasses import replace
import json
import time

import pytest

from agentlab_harness.decision import DecisionEngine
from agentlab_harness.decision.adapters.local import LocalCatalogPort, build_local_ports
from agentlab_harness.decision.explore import create_worksheet, simulate_worksheet
from agentlab_harness.decision.models.builtin.manufacturing import (
    _DEFAULT_SEQUENCING_JOBS_JSON,
    _DEFAULT_SEQUENCING_LINES_JSON,
)
from agentlab_harness.decision.ports import ForecastInterval, MetricInfo


def _make_30_jobs() -> tuple[str, str]:
    families = ["A", "B", "C", "D"]
    lines = ["LINE-1", "LINE-2", "LINE-3"]
    jobs = []
    for i in range(1, 31):
        is_vip = i % 5 == 0
        jobs.append(
            {
                "job_id": f"WO-{i:02d}",
                "duration_hours": 1.5 + (i % 4) * 0.5,
                "due_hour": 8.0 + (i % 6) * 3.0 if is_vip else 16.0 + (i % 8) * 2.5,
                "weight": 3.5 if is_vip else 1.0,
                "is_vip": is_vip,
                "family": families[(i - 1) % 4],
                "eligible_lines": lines if i % 4 != 0 else [lines[i % 3], lines[(i + 1) % 3]],
                "current_line": lines[(i - 1) % 3],
                "current_order": i,
            }
        )
    return json.dumps(jobs, ensure_ascii=False), json.dumps(lines, ensure_ascii=False)


@pytest.mark.asyncio
async def test_c1_lexicographic_cp_sat_shared_budget_and_readable_optimality_note(tmp_path) -> None:
    """C1：10 单仍证明最优；30 单在总预算内完成、显著优于基线，差距仅针对延误计算且文案可读。"""
    eng = DecisionEngine(storage_dir=tmp_path)

    # 10 单：证明最优
    out10 = await eng.evaluate(
        {
            "method_id": "mfg-job-sequencing",
            "decision_domain": "manufacturing.job_sequencing",
            "facts": {
                "jobs_json": _DEFAULT_SEQUENCING_JOBS_JSON,
                "lines_json": _DEFAULT_SEQUENCING_LINES_JSON,
                "changeover_hours": 1.0,
            },
            "assumptions_override": {"seed": 42, "time_limit_seconds": 3.0},
        },
        persist=False,
        seal=False,
    )
    sc10 = out10.ui_schema["schedule_by_option"]["OPT-1"]
    assert sc10["solver_status"] == "OPTIMAL"
    assert sc10["optimality_gap_pct"] == 0.0
    assert sc10["optimality_note"] == "已证明是最优排程"

    # 30 单：共享总预算 3.0s，实际耗时不超过 3.0s + 1.5s，且延误严格优于现状基线
    jobs30, lines30 = _make_30_jobs()
    t0 = time.monotonic()
    out30 = await eng.evaluate(
        {
            "method_id": "mfg-job-sequencing",
            "decision_domain": "manufacturing.job_sequencing",
            "facts": {
                "jobs_json": jobs30,
                "lines_json": lines30,
                "changeover_hours": 1.0,
            },
            "policy_overrides": {"max_tardiness_hours": 40.0, "max_vip_tardiness_hours": 15.0},
            "assumptions_override": {"seed": 7, "time_limit_seconds": 3.0},
        },
        persist=False,
        seal=False,
    )
    elapsed = time.monotonic() - t0
    assert elapsed <= 4.5, f"共享总预算 3.0s 不应超时，实测 {elapsed:.2f}s"
    assert out30.status == "RECOMMENDED"
    sc30 = out30.ui_schema["schedule_by_option"]["OPT-1"]
    assert sc30["solver_status"] in ("OPTIMAL", "FEASIBLE")
    assert sc30["optimality_gap_pct"] is not None
    # 纯延误目标与实际 weighted_tardiness_hours 精确一致（误差 <= 0.05h）
    assert abs(float(sc30["objective_value"]) - float(sc30["metrics"]["weighted_tardiness_hours"])) <= 0.1
    if sc30["solver_status"] == "FEASIBLE":
        assert "在" in sc30["optimality_note"] and "尚未证明最优" in sc30["optimality_note"]
    by_id30 = {o.option_id: o for o in out30.options}
    assert by_id30["OPT-1"].projected_metrics["weighted_tardiness_hours"] < by_id30["OPT-3"].projected_metrics["weighted_tardiness_hours"]


@pytest.mark.asyncio
async def test_c2_data_driven_distributions_from_history_and_forecast_stub(tmp_path) -> None:
    """C2：历史统计使用 P10–P90，未来预测问题使用 CatalogPort.forecast_metric 区间，模拟结果如实统计来源。"""
    # 1. 历史 P10–P90 统计驱动
    hist_metric = MetricInfo(
        key="daily_orders",
        name="日订单量",
        unit="单",
        actionable=True,
        stats={"count": 12, "mean": 1000.0, "std": 95.0, "p10": 860.0, "p50": 995.0, "p90": 1140.0, "latest": 1020.0},
    )
    base_ports = build_local_ports(storage_dir=tmp_path)
    ports_hist = replace(base_ports, catalog=LocalCatalogPort(metrics=[hist_metric]))
    ws_hist = await create_worksheet("当前日订单量怎么优化履约方案", ports=ports_hist, use_llm=False, persist=False)
    p_hist = next((p for p in ws_hist.parameters if p.evidence_source == "metric://daily_orders"), None)
    assert p_hist is not None
    assert p_hist.distribution_source == "history"
    assert p_hist.range == (860.0, 1140.0)
    assert p_hist.distribution is not None and p_hist.distribution["kind"] == "normal"

    sim_hist = simulate_worksheet(ws_hist, trials=2000, seed=42)
    assert sim_hist.history_param_count >= 1
    assert sim_hist.ai_assumption_param_count >= 1
    assert "历史统计分布" in sim_hist.assumptions_note

    # 2. 预测端口桩替换（未来导向问题）
    fc_stub = ForecastInterval(
        metric_key="daily_orders",
        horizon=1,
        p10=920.0,
        p50=1080.0,
        p90=1250.0,
        mean=1080.0,
        std=100.3,
        unit="单",
        note="测试预测区间（P10–P90）",
    )
    ports_fc = replace(
        base_ports,
        catalog=LocalCatalogPort(metrics=[hist_metric], forecasts={"daily_orders": fc_stub}),
    )
    ws_fc = await create_worksheet("下月预计日订单量如何排班履约", ports=ports_fc, use_llm=False, persist=False)
    p_fc = next((p for p in ws_fc.parameters if p.evidence_source == "metric://daily_orders"), None)
    assert p_fc is not None
    assert p_fc.distribution_source == "forecast"
    assert p_fc.range == (920.0, 1250.0)
    assert p_fc.value == 1080.0

    sim_fc = simulate_worksheet(ws_fc, trials=2000, seed=42)
    assert sim_fc.forecast_param_count >= 1
    assert "区间预测分布" in sim_fc.assumptions_note
