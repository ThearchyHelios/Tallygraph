"""OR-Tools CP-SAT 多产线工单组合排程求解器与路由验证。"""
from __future__ import annotations

import json
import time

import pytest

from agentlab_harness.decision import DecisionEngine
from agentlab_harness.decision.intake import clear_intake_cache, run_intake
from agentlab_harness.decision.models.builtin.manufacturing import (
    _DEFAULT_SEQUENCING_JOBS_JSON,
    _DEFAULT_SEQUENCING_LINES_JSON,
)
from dataclasses import replace

from agentlab_harness.decision.ports import get_decision_ports


def _build_30_jobs_fixture() -> tuple[str, str]:
    families = ["A", "B", "C", "D"]
    lines = ["LINE-1", "LINE-2", "LINE-3"]
    jobs = []
    for i in range(1, 31):
        fam = families[(i - 1) % len(families)]
        is_vip = (i % 5 == 0)
        elig = lines if i % 4 != 0 else [lines[i % 3], lines[(i + 1) % 3]]
        dur = 1.5 + (i % 4) * 0.5
        due = 8.0 + (i % 6) * 3.0 if is_vip else 16.0 + (i % 8) * 2.5
        jobs.append(
            {
                "job_id": f"WO-{i:02d}",
                "duration_hours": dur,
                "due_hour": due,
                "weight": 3.5 if is_vip else 1.0,
                "is_vip": is_vip,
                "family": fam,
                "eligible_lines": elig,
                "current_line": lines[(i - 1) % 3],
                "current_order": i,
            }
        )
    return json.dumps(jobs, ensure_ascii=False), json.dumps(lines, ensure_ascii=False)


@pytest.mark.asyncio
async def test_sequencing_10_jobs_optimal_deterministic_and_beats_baseline(tmp_path):
    """10 工单 2 产线：证明全局最优（gap=0%）、同种子 100% 可复现、严格优于现状基线且输出甘特图数据。"""
    eng = DecisionEngine(storage_dir=tmp_path)
    req = {
        "method_id": "mfg-job-sequencing",
        "decision_domain": "manufacturing.job_sequencing",
        "trigger_event": "下周 10 张工单在 LINE-A/LINE-B 两条产线重排",
        "facts": {
            "jobs_json": _DEFAULT_SEQUENCING_JOBS_JSON,
            "lines_json": _DEFAULT_SEQUENCING_LINES_JSON,
            "changeover_hours": 1.0,
        },
        "assumptions_override": {"seed": 42, "time_limit_seconds": 3.0},
    }

    out1 = await eng.evaluate(req, persist=False, seal=False)
    out2 = await eng.evaluate(req, persist=False, seal=False)

    assert out1.status == "RECOMMENDED"
    assert out1.method_used is not None
    assert out1.method_used.execution_engine == "ortools_cp_sat"
    assert out1.recommended_option_id in ("OPT-1", "OPT-2")
    assert out1.recommended_option_id == out2.recommended_option_id

    by_id1 = {o.option_id: o for o in out1.options}
    by_id2 = {o.option_id: o for o in out2.options}
    assert by_id1["OPT-1"].projected_metrics == by_id2["OPT-1"].projected_metrics
    assert by_id1["OPT-2"].projected_metrics == by_id2["OPT-2"].projected_metrics

    # CP-SAT 加权最优严格优于维持现状基线 OPT-3
    assert by_id1["OPT-1"].projected_metrics["weighted_tardiness_hours"] < by_id1["OPT-3"].projected_metrics["weighted_tardiness_hours"]

    # 校验甘特图 ui_schema 与 OPTIMAL 证明
    ui = out1.ui_schema
    assert ui.get("visual_plugin") == "schedule_gantt"
    assert ui.get("lines") == ["LINE-A", "LINE-B"]
    sched1 = ui["schedule_by_option"]["OPT-1"]
    assert sched1["solver_status"] == "OPTIMAL"
    assert sched1["optimality_gap_pct"] == 0.0
    assert len(sched1["tasks"]) == 10
    assert sched1["tasks"] == out2.ui_schema["schedule_by_option"]["OPT-1"]["tasks"]


@pytest.mark.asyncio
async def test_sequencing_30_jobs_3_lines_reports_gap_and_is_reproducible(tmp_path):
    """30 工单 3 产线：在时间预算内产出可行/最优解，报告 optimality_gap_pct 且同种子完全可复现。"""
    jobs_json, lines_json = _build_30_jobs_fixture()
    eng = DecisionEngine(storage_dir=tmp_path)
    req = {
        "method_id": "mfg-job-sequencing",
        "decision_domain": "manufacturing.job_sequencing",
        "trigger_event": "30 张工单 3 条产线周排程",
        "facts": {
            "jobs_json": jobs_json,
            "lines_json": lines_json,
            "changeover_hours": 1.0,
        },
        "policy_overrides": {"max_tardiness_hours": 40.0, "max_vip_tardiness_hours": 15.0},
        "assumptions_override": {"seed": 7, "time_limit_seconds": 1.5},
    }

    t0 = time.monotonic()
    out1 = await eng.evaluate(req, persist=False, seal=False)
    elapsed = time.monotonic() - t0
    out2 = await eng.evaluate(req, persist=False, seal=False)

    assert elapsed < 10.0
    assert out1.status == "RECOMMENDED"
    sched1 = out1.ui_schema["schedule_by_option"]["OPT-1"]
    assert sched1["solver_status"] in ("OPTIMAL", "FEASIBLE")
    assert sched1["optimality_gap_pct"] is not None and sched1["optimality_gap_pct"] >= 0.0
    assert len(sched1["tasks"]) == 30
    assert sched1["tasks"] == out2.ui_schema["schedule_by_option"]["OPT-1"]["tasks"]

    by_id = {o.option_id: o for o in out1.options}
    assert by_id["OPT-1"].projected_metrics["weighted_tardiness_hours"] <= by_id["OPT-3"].projected_metrics["weighted_tardiness_hours"]


def test_short_solve_reaches_a_valid_schedule_with_limited_search_work(monkeypatch):
    """用确定性工作量重现短时限下的 CPU 竞争。仍由真正的求解器检查约束、计算下界。"""
    _check_short_solve(monkeypatch, 0.15)


def test_prove_zero_tardiness_even_when_search_work_is_scarce(monkeypatch):
    _check_short_solve(monkeypatch, 0.01)


def _check_short_solve(monkeypatch, work_limit):
    from ortools.sat.python import cp_model
    from agentlab_harness.decision.solvers import sequencing

    solve = cp_model.CpSolver.Solve
    proofs = []

    def bounded(self, model):
        self.parameters.max_deterministic_time = work_limit
        status = solve(self, model)
        proofs.append((status, self.ObjectiveValue(), self.BestObjectiveBound()))
        return status

    monkeypatch.setattr(cp_model.CpSolver, "Solve", bounded)
    jobs_json, lines_json = _build_30_jobs_fixture()
    jobs, lines = sequencing._normalize_jobs_and_lines({"jobs_json": jobs_json, "lines_json": lines_json})
    result = sequencing._solve_cp_sat(
        jobs, lines, changeover_hours=1.0, weighted=True, max_tardiness_limit=40,
        vip_tardiness_limit=15, seed=7, time_limit_s=0.825,
    )
    assert proofs[0] == (cp_model.OPTIMAL, 0, 0)
    assert result["solver_status"] == "OPTIMAL"
    assert result["objective_value"] == result["best_bound"] == result["optimality_gap_pct"] == 0
    by_id = {j["job_id"]: j for j in jobs}
    assert sorted(t["job_id"] for t in result["tasks"]) == sorted(by_id)
    previous = {}
    for task in result["tasks"]:
        job = by_id[task["job_id"]]
        line = task["line"]
        assert line in job["eligible_lines"]
        assert task["end_hour"] - task["start_hour"] == job["duration_hours"]
        assert task["end_hour"] <= job["due_hour"]
        if line in previous:
            last = previous[line]
            setup = 1 if last["family"] != job["family"] else 0
            assert task["start_hour"] >= last["end_hour"] + setup
        previous[line] = task


def test_fractional_job_and_setup_hours_match_the_original_deadlines():
    from agentlab_harness.decision.solvers import sequencing

    def solve(deadline, limit=0.25):
        jobs, lines = sequencing._normalize_jobs_and_lines({"lines": ["L"], "jobs": [
            {"job_id": "A", "duration_hours": 1.25, "due_hour": 1.25, "family": "A",
             "hard_deadline_hour": 1.25},
            {"job_id": "B", "duration_hours": 1, "due_hour": 2.25, "family": "B",
             "hard_deadline_hour": deadline, "weight": 1.25, "is_vip": True},
        ]})
        return sequencing._solve_cp_sat(
            jobs, lines, changeover_hours=0.25, weighted=True, max_tardiness_limit=limit,
            vip_tardiness_limit=limit, time_limit_s=0.825,
        )

    accepted = solve(2.50)
    assert accepted["solver_status"] == "OPTIMAL"
    assert [(t["job_id"], t["start_hour"], t["end_hour"]) for t in accepted["tasks"]] == [
        ("A", 0, 1.25), ("B", 1.50, 2.50),
    ]
    assert accepted["metrics"]["total_changeover_hours"] == 0.25
    assert accepted["objective_value"] == accepted["best_bound"] == 0.3125
    for refused in (solve(2.49), solve(2.50, limit=0.24)):
        assert refused["solver_status"] == "INFEASIBLE"
        assert not refused["tasks"]


@pytest.fixture
def search_settings(monkeypatch):
    from ortools.sat.python import cp_model

    solve = cp_model.CpSolver.Solve
    default = cp_model.CpSolver().parameters
    settings = []

    def observe(self, model):
        settings.append((self.parameters.cp_model_presolve, self.parameters.linearization_level))
        return solve(self, model)

    monkeypatch.setattr(cp_model.CpSolver, "Solve", observe)
    return settings, (default.cp_model_presolve, default.linearization_level)


def test_setup_optimization_preserves_tardiness_bounds_and_is_repeatable(search_settings):
    from agentlab_harness.decision.solvers import sequencing

    settings, normal = search_settings
    jobs, lines = sequencing._normalize_jobs_and_lines({"lines": ["L"], "jobs": [
        {"job_id": str(i), "duration_hours": 1, "due_hour": 5 + i, "family": family}
        for i, family in enumerate("ABA")
    ]})
    # The greedy A-B-A order meets every due date but has an avoidable setup.
    schedules = []
    for seconds in (0.825, 0.825, 2.0):
        settings.clear()
        result = sequencing._solve_cp_sat(
            jobs, lines, changeover_hours=1, weighted=True, max_tardiness_limit=0,
            vip_tardiness_limit=0, seed=7, time_limit_s=seconds,
        )
        assert settings == [(False, 0) if seconds < 1 else normal, normal]
        assert result["solver_status"] == "OPTIMAL"
        assert result["objective_value"] == result["best_bound"] == result["optimality_gap_pct"] == 0
        assert result["metrics"]["total_changeover_hours"] == 1 and result["metrics"]["makespan_hours"] == 4
        schedules.append(result["tasks"])
    assert schedules[0] == schedules[1]


@pytest.mark.parametrize("due,deadline,overall,vip,feasible", [
    (1, 5, 2, 2, True), (1, 5, 1.9, 2, False), (1, 5, 2, 1.9, False), (8, 2, 2, 2, False),
])
def test_late_hint_keeps_regular_search_and_all_constraints(search_settings, due, deadline, overall, vip, feasible):
    from agentlab_harness.decision.solvers import sequencing

    settings, normal = search_settings
    jobs, lines = sequencing._normalize_jobs_and_lines({"lines": ["L"], "jobs": [{
        "job_id": "A", "duration_hours": 3, "due_hour": due, "weight": 2.5,
        "is_vip": True, "hard_deadline_hour": deadline,
    }]})
    result = sequencing._solve_cp_sat(
        jobs, lines, changeover_hours=1, weighted=True, max_tardiness_limit=overall,
        vip_tardiness_limit=vip, seed=7, time_limit_s=0.825,
    )
    assert settings[0] == normal
    assert result["feasible_cp"] is feasible
    if feasible:
        assert result["solver_status"] == "OPTIMAL"
        assert result["objective_value"] == result["best_bound"] == 5 and result["optimality_gap_pct"] == 0
    else:
        assert result["solver_status"] == "INFEASIBLE" and not result["tasks"]
        assert result["objective_value"] is result["best_bound"] is result["optimality_gap_pct"] is None


@pytest.mark.asyncio
async def test_sequencing_hard_deadline_and_policy_veto_never_recommends_infeasible(tmp_path):
    """违反单工单硬截止期或交期红线的排程绝不被推荐，全不可行时如实 REFUSED。"""
    impossible_jobs = [
        {"job_id": "WO-A", "duration_hours": 6.0, "due_hour": 5.0, "hard_deadline_hour": 4.0, "weight": 3.0, "is_vip": True, "family": "A", "eligible_lines": ["LINE-A"]},
        {"job_id": "WO-B", "duration_hours": 5.0, "due_hour": 4.0, "hard_deadline_hour": 4.0, "weight": 2.0, "is_vip": True, "family": "B", "eligible_lines": ["LINE-A"]},
    ]
    eng = DecisionEngine(storage_dir=tmp_path)
    out = await eng.evaluate(
        {
            "method_id": "mfg-job-sequencing",
            "decision_domain": "manufacturing.job_sequencing",
            "trigger_event": "不可满足的硬截止期排程校验",
            "facts": {
                "jobs_json": json.dumps(impossible_jobs, ensure_ascii=False),
                "lines_json": json.dumps(["LINE-A"]),
                "changeover_hours": 1.0,
            },
            "policy_overrides": {"max_tardiness_hours": 0.0, "max_vip_tardiness_hours": 0.0},
        },
        persist=False,
        seal=False,
    )

    assert out.status == "REFUSED"
    assert out.recommended_option_id is None
    assert all(not o.feasible for o in out.options)
    assert any(o.constraint_violations for o in out.options)


class _RoutingFakeLLM:
    def __init__(self, payload: dict):
        self._payload = payload

    async def complete_json(self, system_prompt: str, user_prompt: str, *, temperature: float = 0.0, timeout_s: float = 30.0):
        return self._payload, "fake-router", None


@pytest.mark.asyncio
async def test_intake_matches_mfg_job_sequencing_and_refuses_unregistered_combinatorial():
    """多工单排程命中 mfg-job-sequencing（solver_available=True），未注册组合问题（如员工排班）保持 solver_available=False。"""
    clear_intake_cache()
    ports_seq = replace(
        get_decision_ports(),
        llm=_RoutingFakeLLM(
            {
                "intent": "tradeoff",
                "problem_shape": "combinatorial",
                "matched_model_id": "mfg-job-sequencing",
                "uncovered_actions": [],
                "refined_problem": "下周 10 张工单在两条产线上的最优排序",
                "reason": "已匹配多产线工单组合排程优化求解器。",
                "rephrase_suggestions": [],
            }
        ),
    )
    res_seq = await run_intake("下周 10 张工单在 LINE-A 和 LINE-B 两条产线怎么排产排序？", ports=ports_seq)
    assert res_seq.problem_shape == "combinatorial"
    assert res_seq.matched_model_id == "mfg-job-sequencing"
    assert res_seq.solver_available is True
    assert res_seq.intent == "tradeoff"

    clear_intake_cache()
    ports_roster = replace(
        get_decision_ports(),
        llm=_RoutingFakeLLM(
            {
                "intent": "open_goal",
                "problem_shape": "combinatorial",
                "matched_model_id": None,
                "uncovered_actions": [],
                "refined_problem": "30 名员工三班倒月度排班优化",
                "reason": "属于多班次人员排班组合优化问题，暂未注册对应求解器。",
                "rephrase_suggestions": [],
            }
        ),
    )
    res_roster = await run_intake("下个月 30 名员工三班倒怎么排班最公平？", ports=ports_roster)
    assert res_roster.problem_shape == "combinatorial"
    assert res_roster.matched_model_id is None
    assert res_roster.solver_available is False
    assert res_roster.intent == "open_goal"
