"""组合优化求解器：`job_sequencing`（基于 OR-Tools CP-SAT，纯内核零 `app.*` 依赖）。

解决多工单、多产线离散排序调度问题：
- 优化目标：最小化加权总延误（`OPT-1`）与最小化总延误（`OPT-2`），并保留「当前排程基线」（`OPT-BASELINE`）对比；
- 显式硬约束：产线可加工资格（`eligible_lines`）、同产线换型时间（`changeover_hours`）、单工单硬截止期（`hard_deadline_hour`）
  与策略层最大延误/VIP 延误红线；
- 诚实最优性报告：严格输出 CP-SAT 求解状态（`OPTIMAL` / `FEASIBLE`）及相对理论下界的最优性差距（`optimality_gap_pct`）；
- 确定性可复现：固定单线程 + 固定随机种子（`random_seed`），确保相同输入每次求得完全一致的排程。
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from agentlab_harness.decision.schema import DecisionOption, EvidenceRef

# 与工单、基线及甘特图的两位小数一致，避免缩短工时和换型或放宽硬截止。
_SCALE = 100
_WEIGHT_SCALE = 100


def _parse_json_field(raw: Any) -> Any:
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return None
    return raw


def _normalize_jobs_and_lines(facts: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    raw_jobs = _parse_json_field(facts.get("jobs_json") if facts.get("jobs") is None else facts.get("jobs"))
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return [], []
    raw_lines = _parse_json_field(facts.get("lines_json") if facts.get("lines") is None else facts.get("lines"))
    lines: list[str] = []
    if isinstance(raw_lines, list):
        lines = [str(x).strip() for x in raw_lines if str(x).strip()]

    jobs: list[dict[str, Any]] = []
    inferred_lines: list[str] = []
    for idx, item in enumerate(raw_jobs, start=1):
        if not isinstance(item, dict):
            continue
        jid = str(item.get("job_id") or item.get("id") or f"WO-{idx:02d}").strip()
        dur = float(item.get("duration_hours") or item.get("duration") or 0.0)
        if dur <= 0:
            continue
        due = float(item.get("due_hour") if item.get("due_hour") is not None else item.get("due_hours", dur * 2.0))
        weight = max(0.1, float(item.get("weight", 1.0)))
        family = str(item.get("product_family") or item.get("family") or "A").strip()
        elig = item.get("eligible_lines")
        if isinstance(elig, list):
            elig_list = [str(x).strip() for x in elig if str(x).strip()]
        elif isinstance(elig, str):
            elig_list = [x.strip() for x in re.split(r"[,，;/|]+", elig) if x.strip()]
        else:
            elig_list = []
        for ln in elig_list:
            if ln not in inferred_lines:
                inferred_lines.append(ln)
        cur_line = str(item.get("current_line") or "").strip() or None
        if cur_line and cur_line not in inferred_lines:
            inferred_lines.append(cur_line)
        hard_dl = item.get("hard_deadline_hour")
        jobs.append(
            {
                "job_id": jid,
                "duration_hours": round(dur, 2),
                "due_hour": round(due, 2),
                "weight": round(weight, 2),
                "is_vip": bool(item.get("is_vip", weight >= 2.0)),
                "family": family,
                "eligible_lines": elig_list,
                "current_line": cur_line,
                "current_order": int(item["current_order"]) if item.get("current_order") is not None else idx,
                "hard_deadline_hour": round(float(hard_dl), 2) if hard_dl is not None else None,
            }
        )

    if not lines:
        lines = inferred_lines or ["LINE-A", "LINE-B"]
    for job in jobs:
        if not job["eligible_lines"]:
            job["eligible_lines"] = list(lines)
        else:
            job["eligible_lines"] = [ln for ln in job["eligible_lines"] if ln in lines]
    return jobs, lines


def _setup_hours(prev_family: str | None, next_family: str, changeover_hours: float) -> float:
    if prev_family is None or prev_family == next_family:
        return 0.0
    return max(0.0, float(changeover_hours))


def _evaluate_baseline_schedule(
    jobs: list[dict[str, Any]],
    lines: list[str],
    changeover_hours: float,
) -> dict[str, Any]:
    """按输入/既有顺序计算「维持当前排程」基线（含精确换型时间与延误统计）。"""
    ordered = sorted(jobs, key=lambda j: (j["current_order"], j["job_id"]))
    line_clock: dict[str, float] = {ln: 0.0 for ln in lines}
    line_last_fam: dict[str, str | None] = {ln: None for ln in lines}
    tasks: list[dict[str, Any]] = []
    total_changeover = 0.0

    for idx, job in enumerate(ordered):
        elig = job["eligible_lines"] or lines
        if job["current_line"] and job["current_line"] in elig:
            chosen_line = job["current_line"]
        else:
            chosen_line = elig[idx % len(elig)]
        setup = _setup_hours(line_last_fam[chosen_line], job["family"], changeover_hours)
        start = round(line_clock[chosen_line] + setup, 2)
        end = round(start + job["duration_hours"], 2)
        tardiness = round(max(0.0, end - job["due_hour"]), 2)
        line_clock[chosen_line] = end
        line_last_fam[chosen_line] = job["family"]
        total_changeover += setup
        tasks.append(
            {
                "job_id": job["job_id"],
                "line": chosen_line,
                "family": job["family"],
                "start_hour": start,
                "end_hour": end,
                "setup_hours": round(setup, 2),
                "due_hour": job["due_hour"],
                "tardiness_hours": tardiness,
                "is_tardy": tardiness > 1e-6,
                "weight": job["weight"],
                "is_vip": job["is_vip"],
                "hard_deadline_hour": job["hard_deadline_hour"],
            }
        )

    return _summarize_schedule(
        tasks=tasks,
        solver_status="BASELINE",
        optimality_gap_pct=None,
        objective_value=None,
        best_bound=None,
        total_changeover=total_changeover,
    )


def _summarize_schedule(
    *,
    tasks: list[dict[str, Any]],
    solver_status: str,
    optimality_gap_pct: float | None,
    objective_value: float | None,
    best_bound: float | None,
    total_changeover: float,
) -> dict[str, Any]:
    tasks.sort(key=lambda t: (t["line"], t["start_hour"], t["job_id"]))
    makespan = max((t["end_hour"] for t in tasks), default=0.0)
    total_tardiness = sum(t["tardiness_hours"] for t in tasks)
    weighted_tardiness = sum(t["tardiness_hours"] * t["weight"] for t in tasks)
    max_tardiness = max((t["tardiness_hours"] for t in tasks), default=0.0)
    vip_tardiness = sum(t["tardiness_hours"] for t in tasks if t.get("is_vip"))
    tardy_count = sum(1 for t in tasks if t["is_tardy"])
    hard_dl_breaches = sum(
        1
        for t in tasks
        if t.get("hard_deadline_hour") is not None and t["end_hour"] > float(t["hard_deadline_hour"]) + 1e-6
    )
    on_time_rate = round((len(tasks) - tardy_count) / max(1, len(tasks)), 4)

    return {
        "solver_status": solver_status,
        "optimality_gap_pct": optimality_gap_pct,
        "objective_value": round(objective_value, 4) if objective_value is not None else None,
        "best_bound": round(best_bound, 4) if best_bound is not None else None,
        "metrics": {
            "weighted_tardiness_hours": round(weighted_tardiness, 2),
            "total_tardiness_hours": round(total_tardiness, 2),
            "max_tardiness_hours": round(max_tardiness, 2),
            "vip_tardiness_hours": round(vip_tardiness, 2),
            "total_changeover_hours": round(total_changeover, 2),
            "makespan_hours": round(makespan, 2),
            "on_time_rate": on_time_rate,
            "tardy_jobs_count": float(tardy_count),
            "hard_deadline_breaches": float(hard_dl_breaches),
        },
        "tasks": tasks,
    }


def _build_greedy_hint(
    jobs: list[dict[str, Any]],
    lines: list[str],
    changeover_hours: float,
    *,
    weighted: bool,
) -> dict[int, tuple[int, int]]:
    """确定性 WSPT/EDD 启发式热启动，为 CP-SAT 立即提供可行解上界（返回 job_idx -> (line_idx, start_scaled)）。"""
    line_idx_map = {ln: idx for idx, ln in enumerate(lines)}
    setup_scaled = int(round(max(0.0, changeover_hours) * _SCALE))
    order = sorted(
        range(len(jobs)),
        key=lambda j: (
            jobs[j]["due_hour"] / max(0.5, jobs[j]["weight"]) if weighted else jobs[j]["due_hour"],
            -jobs[j]["weight"],
            jobs[j]["duration_hours"],
            jobs[j]["job_id"],
        ),
    )
    line_clock = [0 for _ in lines]
    line_last_fam: list[str | None] = [None for _ in lines]
    hint: dict[int, tuple[int, int]] = {}
    for j in order:
        job = jobs[j]
        elig_m = [line_idx_map[ln] for ln in job["eligible_lines"] if ln in line_idx_map] or list(range(len(lines)))
        best_m = elig_m[0]
        best_start = 10**9
        for m in elig_m:
            su = 0 if (line_last_fam[m] is None or line_last_fam[m] == job["family"]) else setup_scaled
            st = line_clock[m] + su
            if st < best_start:
                best_start = st
                best_m = m
        dur_s = max(1, int(round(job["duration_hours"] * _SCALE)))
        hint[j] = (best_m, best_start)
        line_clock[best_m] = best_start + dur_s
        line_last_fam[best_m] = job["family"]
    return hint


def _solve_cp_sat(
    jobs: list[dict[str, Any]],
    lines: list[str],
    *,
    changeover_hours: float,
    weighted: bool,
    max_tardiness_limit: float | None,
    vip_tardiness_limit: float | None,
    enforce_hard_deadlines: bool = True,
    seed: int = 42,
    time_limit_s: float = 3.0,
) -> dict[str, Any]:
    """用 OR-Tools CP-SAT 分层求解：
    - 第一层：只最小化（加权）延误，最优性差距严格只针对延误计算；
    - 第二层：锁定第一层延误上界，最小化换型耗时与总完工时间。
    """
    from ortools.sat.python import cp_model

    t_start = time.monotonic()
    model = cp_model.CpModel()
    n_jobs = len(jobs)
    n_lines = len(lines)
    setup_scaled = int(round(max(0.0, changeover_hours) * _SCALE))

    durs = [max(1, int(round(j["duration_hours"] * _SCALE))) for j in jobs]
    dues = [max(0, int(round(j["due_hour"] * _SCALE))) for j in jobs]
    on_time_limits = dues.copy()
    weights_int = [
        max(1, int(round(j["weight"] * _WEIGHT_SCALE))) if weighted else _WEIGHT_SCALE for j in jobs
    ]
    families = [j["family"] for j in jobs]

    horizon = sum(durs) + n_jobs * max(setup_scaled, 1) + max(dues, default=0) + 10

    # 全局工单起止变量与延误变量
    job_starts = [model.NewIntVar(0, horizon, f"s_{j}") for j in range(n_jobs)]
    job_ends = [model.NewIntVar(0, horizon, f"e_{j}") for j in range(n_jobs)]
    tardiness = [model.NewIntVar(0, horizon, f"tard_{j}") for j in range(n_jobs)]
    makespan = model.NewIntVar(0, horizon, "makespan")

    for j in range(n_jobs):
        model.Add(job_ends[j] == job_starts[j] + durs[j])
        model.Add(tardiness[j] >= job_ends[j] - dues[j])
        model.Add(makespan >= job_ends[j])
        if enforce_hard_deadlines and jobs[j]["hard_deadline_hour"] is not None:
            dl_scaled = int(round(float(jobs[j]["hard_deadline_hour"]) * _SCALE))
            model.Add(job_ends[j] <= dl_scaled)
            on_time_limits[j] = min(dues[j], dl_scaled)
        if max_tardiness_limit is not None:
            model.Add(tardiness[j] <= int(round(max(0.0, max_tardiness_limit) * _SCALE)))

    if vip_tardiness_limit is not None:
        vip_indices = [j for j in range(n_jobs) if jobs[j]["is_vip"]]
        if vip_indices:
            model.Add(sum(tardiness[j] for j in vip_indices) <= int(round(max(0.0, vip_tardiness_limit) * _SCALE)))

    # 产线分配与带换型时间的 Circuit 排序约束
    pres: dict[tuple[int, int], Any] = {}
    line_jobs: dict[int, list[int]] = {m: [] for m in range(n_lines)}
    line_name_to_idx = {ln: idx for idx, ln in enumerate(lines)}

    for j, job in enumerate(jobs):
        elig_m = [line_name_to_idx[ln] for ln in job["eligible_lines"] if ln in line_name_to_idx]
        if not elig_m:
            elig_m = list(range(n_lines))
        p_vars = []
        for m in elig_m:
            b = model.NewBoolVar(f"pres_{j}_{m}")
            pres[(j, m)] = b
            p_vars.append(b)
            line_jobs[m].append(j)
        model.AddExactlyOne(p_vars)

    changeover_terms: list[Any] = []
    for m in range(n_lines):
        m_jobs = line_jobs[m]
        if not m_jobs:
            continue
        intervals = []
        for j in m_jobs:
            iv = model.NewOptionalIntervalVar(job_starts[j], durs[j], job_ends[j], pres[(j, m)], f"iv_{j}_{m}")
            intervals.append(iv)
        model.AddNoOverlap(intervals)

        if setup_scaled > 0 and len(m_jobs) <= 35:
            arcs: list[tuple[int, int, Any]] = []
            line_empty = model.NewBoolVar(f"empty_{m}")
            model.Add(sum(pres[(j, m)] for j in m_jobs) == 0).OnlyEnforceIf(line_empty)
            model.Add(sum(pres[(j, m)] for j in m_jobs) >= 1).OnlyEnforceIf(line_empty.Not())
            arcs.append((0, 0, line_empty))

            for idx_i, ji in enumerate(m_jobs, start=1):
                arcs.append((idx_i, idx_i, pres[(ji, m)].Not()))
                first_b = model.NewBoolVar(f"arc_{m}_0_{idx_i}")
                last_b = model.NewBoolVar(f"arc_{m}_{idx_i}_0")
                model.AddImplication(first_b, pres[(ji, m)])
                model.AddImplication(last_b, pres[(ji, m)])
                arcs.append((0, idx_i, first_b))
                arcs.append((idx_i, 0, last_b))

                for idx_j, jj in enumerate(m_jobs, start=1):
                    if idx_i == idx_j:
                        continue
                    arc_b = model.NewBoolVar(f"arc_{m}_{idx_i}_{idx_j}")
                    model.AddImplication(arc_b, pres[(ji, m)])
                    model.AddImplication(arc_b, pres[(jj, m)])
                    s_ij = 0 if families[ji] == families[jj] else setup_scaled
                    model.Add(job_starts[jj] >= job_ends[ji] + s_ij).OnlyEnforceIf(arc_b)
                    if s_ij > 0:
                        changeover_terms.append(arc_b * s_ij)
                    arcs.append((idx_i, idx_j, arc_b))
            model.AddCircuit(arcs)

    # 启发式热启动提示，加速大规模（30+ 单）在 ARM 机器上的首次可行解定位
    greedy = _build_greedy_hint(jobs, lines, changeover_hours, weighted=weighted)
    for j, (hm, hstart) in greedy.items():
        if (j, hm) in pres:
            model.AddHint(pres[(j, hm)], 1)
            model.AddHint(job_starts[j], hstart)

    # 第一层目标：仅最小化（加权）延误，使最优性差距严格反映延误指标
    tard_obj = sum(weights_int[j] * tardiness[j] for j in range(n_jobs))
    model.Minimize(tard_obj)

    layer1_budget = max(0.25, float(time_limit_s) * 0.78)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = layer1_budget
    solver.parameters.random_seed = int(seed)
    solver.parameters.num_search_workers = 1
    # 短时限下逐个试探换型回路的布尔变量可能在检查热启动解前耗完预算。
    if layer1_budget <= 1.0:
        solver.parameters.cp_model_probing_level = 0
        # 延误非负。提示若能按时完成全部工单，线性松弛无法进一步提升零下界。
        # 让 CP-SAT 直接核验分配、换型和截止期。第二层仍独立优化换型和完工时间。
        if enforce_hard_deadlines and len(greedy) == n_jobs and all(
            (j, line) in pres and start + durs[j] <= on_time_limits[j]
            for j, (line, start) in greedy.items()
        ):
            solver.parameters.cp_model_presolve = False
            solver.parameters.linearization_level = 0

    status = solver.Solve(model)
    status_name = solver.StatusName(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {
            "solver_status": status_name,
            "feasible_cp": False,
            "optimality_gap_pct": None,
            "objective_value": None,
            "best_bound": None,
            "elapsed_seconds": round(time.monotonic() - t_start, 2),
            "metrics": {},
            "tasks": [],
        }

    obj_val = float(solver.ObjectiveValue())
    bound_val = float(solver.BestObjectiveBound())
    if status == cp_model.OPTIMAL or obj_val <= 1e-9:
        status_name = "OPTIMAL"
        gap_pct = 0.0
    else:
        gap_pct = round(max(0.0, (obj_val - max(0.0, bound_val)) / max(1e-9, obj_val) * 100.0), 2)

    # 记录第一层解作为兜底与热启动
    best_starts = [solver.Value(job_starts[j]) for j in range(n_jobs)]
    best_ends = [solver.Value(job_ends[j]) for j in range(n_jobs)]
    best_line_idx = [
        next((m for m in range(n_lines) if (j, m) in pres and solver.Value(pres[(j, m)]) == 1), 0)
        for j in range(n_jobs)
    ]

    # 第二层目标：锁定第一层最优延误，优化换型耗时与总完工时间（共享剩余时间预算）
    rem_budget = min(0.6, float(time_limit_s) - (time.monotonic() - t_start))
    if rem_budget >= 0.12:
        model.ClearHints()
        for j in range(n_jobs):
            model.AddHint(job_starts[j], best_starts[j])
            for m in range(n_lines):
                if (j, m) in pres:
                    model.AddHint(pres[(j, m)], 1 if m == best_line_idx[j] else 0)
        model.Add(tard_obj <= int(round(obj_val)))
        setup_obj = sum(changeover_terms) if changeover_terms else 0
        model.Minimize(setup_obj * 5 + makespan)
        solver2 = cp_model.CpSolver()
        solver2.parameters.max_time_in_seconds = rem_budget
        solver2.parameters.cp_model_probing_level = 0  # 换型优化最多只有 0.6 秒
        solver2.parameters.random_seed = int(seed)
        solver2.parameters.num_search_workers = 1
        st2 = solver2.Solve(model)
        if st2 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            best_starts = [solver2.Value(job_starts[j]) for j in range(n_jobs)]
            best_ends = [solver2.Value(job_ends[j]) for j in range(n_jobs)]
            best_line_idx = [
                next((m for m in range(n_lines) if (j, m) in pres and solver2.Value(pres[(j, m)]) == 1), 0)
                for j in range(n_jobs)
            ]

    elapsed_s = round(time.monotonic() - t_start, 2)

    # 提取按产线排序的排程明细并精确核算换型时间
    raw_by_line: dict[str, list[tuple[float, dict[str, Any]]]] = {ln: [] for ln in lines}
    for j, job in enumerate(jobs):
        assigned_line = lines[best_line_idx[j]]
        st_h = round(best_starts[j] / _SCALE, 2)
        en_h = round(best_ends[j] / _SCALE, 2)
        raw_by_line[assigned_line].append((st_h, {**job, "start_hour": st_h, "end_hour": en_h, "line": assigned_line}))

    tasks: list[dict[str, Any]] = []
    total_changeover = 0.0
    for ln in lines:
        seq = sorted(raw_by_line[ln], key=lambda item: (item[0], item[1]["job_id"]))
        prev_fam: str | None = None
        for _, item in seq:
            su = _setup_hours(prev_fam, item["family"], changeover_hours)
            total_changeover += su
            prev_fam = item["family"]
            tard_h = round(max(0.0, item["end_hour"] - item["due_hour"]), 2)
            tasks.append(
                {
                    "job_id": item["job_id"],
                    "line": ln,
                    "family": item["family"],
                    "start_hour": item["start_hour"],
                    "end_hour": item["end_hour"],
                    "setup_hours": round(su, 2),
                    "due_hour": item["due_hour"],
                    "tardiness_hours": tard_h,
                    "is_tardy": tard_h > 1e-6,
                    "weight": item["weight"],
                    "is_vip": item["is_vip"],
                    "hard_deadline_hour": item["hard_deadline_hour"],
                }
            )

    summary = _summarize_schedule(
        tasks=tasks,
        solver_status=status_name,
        optimality_gap_pct=gap_pct,
        objective_value=round(obj_val / (_SCALE * _WEIGHT_SCALE), 4),
        best_bound=round(max(0.0, bound_val) / (_SCALE * _WEIGHT_SCALE), 4),
        total_changeover=total_changeover,
    )
    summary["feasible_cp"] = True
    summary["elapsed_seconds"] = elapsed_s
    return summary


def seq_check_eligibility(facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    jobs, lines = _normalize_jobs_and_lines(facts)
    if not jobs:
        return {
            "status": "NEEDS_INPUT",
            "missing_inputs": [
                {
                    "field": "jobs_json",
                    "reason": "缺少待排程工单清单（需包含 job_id、duration_hours、due_hour）",
                    "acquisition_hint": "请传入工单 JSON 数组或绑定 MES 待排工单队列",
                }
            ],
        }
    if not lines:
        return {
            "status": "NEEDS_INPUT",
            "missing_inputs": [
                {
                    "field": "lines_json",
                    "reason": "缺少可用产线列表",
                    "acquisition_hint": "请提供产线名称列表，如 [\"LINE-A\", \"LINE-B\"]",
                }
            ],
        }
    if any(not j["eligible_lines"] for j in jobs):
        bad = [j["job_id"] for j in jobs if not j["eligible_lines"]]
        return {
            "status": "REFUSED",
            "reason": f"工单 {', '.join(bad[:5])} 没有匹配到任何可用产线（eligible_lines 与 lines 无交集）",
        }
    return {"status": "OK"}


def seq_solve(facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
    """多工单多产线分层排序求解入口：所有方案共享同一总时间预算，最优性差距严格针对延误指标计算。"""
    t0_all = time.monotonic()
    jobs, lines = _normalize_jobs_and_lines(facts)
    changeover_hours = float(facts.get("changeover_hours", assumptions.get("changeover_hours", 1.0)))
    seed = int(facts.get("seed", assumptions.get("seed", 42)))
    total_budget_s = max(0.8, float(facts.get("time_limit_seconds", assumptions.get("time_limit_seconds", 4.0))))
    deadline = t0_all + total_budget_s
    max_tard_policy = policy.get("max_tardiness_hours")
    vip_tard_policy = policy.get("max_vip_tardiness_hours")

    # 1. 基线方案：维持当前排程顺序
    baseline = _evaluate_baseline_schedule(jobs, lines, changeover_hours)
    base_wtard = float(baseline["metrics"].get("weighted_tardiness_hours") or 0.0)
    base_ttard = float(baseline["metrics"].get("total_tardiness_hours") or 0.0)

    def _solve_with_fallback(*, weighted: bool, slot_budget: float) -> dict[str, Any]:
        slot_deadline = min(deadline, time.monotonic() + max(0.3, slot_budget))
        res = _solve_cp_sat(
            jobs,
            lines,
            changeover_hours=changeover_hours,
            weighted=weighted,
            max_tardiness_limit=float(max_tard_policy) if max_tard_policy is not None else None,
            vip_tardiness_limit=float(vip_tard_policy) if vip_tard_policy is not None else None,
            enforce_hard_deadlines=True,
            seed=seed,
            time_limit_s=max(0.25, slot_deadline - time.monotonic()),
        )
        if not res.get("feasible_cp") and res.get("solver_status") == "INFEASIBLE":
            res = _solve_cp_sat(
                jobs,
                lines,
                changeover_hours=changeover_hours,
                weighted=weighted,
                max_tardiness_limit=None,
                vip_tardiness_limit=None,
                enforce_hard_deadlines=True,
                seed=seed,
                time_limit_s=max(0.25, min(0.8, deadline - time.monotonic())),
            )
        if not res.get("feasible_cp") and res.get("solver_status") == "INFEASIBLE":
            res = _solve_cp_sat(
                jobs,
                lines,
                changeover_hours=changeover_hours,
                weighted=weighted,
                max_tardiness_limit=None,
                vip_tardiness_limit=None,
                enforce_hard_deadlines=False,
                seed=seed,
                time_limit_s=max(0.25, min(0.6, deadline - time.monotonic())),
            )
        return res

    # 2 & 3. 共享总预算：加权延误最优（55% 预算）+ 总延误最优（剩余预算）
    weighted_res = _solve_with_fallback(weighted=True, slot_budget=total_budget_s * 0.55)
    rem_for_opt2 = max(0.3, deadline - time.monotonic())
    equal_res = _solve_with_fallback(weighted=False, slot_budget=rem_for_opt2)

    def _opt_status_note(res: dict[str, Any], *, metric_key: str, base_val: float) -> str:
        st = res.get("solver_status") or "UNKNOWN"
        gap = res.get("optimality_gap_pct")
        sec = float(res.get("elapsed_seconds") or 0.0)
        cur_val = float((res.get("metrics") or {}).get(metric_key) or 0.0)
        if st == "OPTIMAL":
            return "已证明是最优排程"
        if st == "FEASIBLE":
            red_part = ""
            if base_val > 1e-6 and cur_val < base_val:
                red_pct = (base_val - cur_val) / base_val * 100.0
                red_part = f"，延误比现状少 {red_pct:.1f}%"
            gap_part = f"（与延误理论下界相差 {gap:.1f}%）" if gap is not None else ""
            return f"在 {max(0.1, sec):.1f} 秒内找到的最好方案{red_part}；尚未证明最优{gap_part}"
        return f"求解状态：{st}"

    options: list[DecisionOption] = []
    schedule_by_option: dict[str, Any] = {}

    if weighted_res.get("feasible_cp"):
        w_note = _opt_status_note(weighted_res, metric_key="weighted_tardiness_hours", base_val=base_wtard)
        w_m = weighted_res["metrics"]
        w_feas = w_m.get("hard_deadline_breaches", 0.0) == 0.0
        options.append(
            DecisionOption(
                option_id="OPT-1",
                summary=f"VIP 优先加权最优排程（加权延误 {w_m['weighted_tardiness_hours']}h，换型 {w_m['total_changeover_hours']}h）",
                is_baseline=False,
                feasible=w_feas,
                constraint_violations=([] if w_feas else ["存在工单突破单工单硬截止期"]),
                projected_metrics=w_m,
                trade_offs=[
                    w_note,
                    f"共排产 {len(jobs)} 张工单、{len(lines)} 条产线，准时率 {w_m['on_time_rate'] * 100:.1f}%",
                ],
                action_params={"strategy": "weighted_tardiness_cp_sat", "seed": seed},
            )
        )
        schedule_by_option["OPT-1"] = {**weighted_res, "optimality_note": w_note}

    if equal_res.get("feasible_cp"):
        e_note = _opt_status_note(equal_res, metric_key="total_tardiness_hours", base_val=base_ttard)
        e_m = equal_res["metrics"]
        e_feas = e_m.get("hard_deadline_breaches", 0.0) == 0.0
        options.append(
            DecisionOption(
                option_id="OPT-2",
                summary=f"全局总延误最小排程（总延误 {e_m['total_tardiness_hours']}h，换型 {e_m['total_changeover_hours']}h）",
                is_baseline=False,
                feasible=e_feas,
                constraint_violations=([] if e_feas else ["存在工单突破单工单硬截止期"]),
                projected_metrics=e_m,
                trade_offs=[
                    e_note,
                    "所有工单按等权优化，普通工单平均等待更短，但高权重 VIP 工单可能小幅让位",
                ],
                action_params={"strategy": "equal_tardiness_cp_sat", "seed": seed},
            )
        )
        schedule_by_option["OPT-2"] = {**equal_res, "optimality_note": e_note}

    b_m = baseline["metrics"]
    b_feas = b_m.get("hard_deadline_breaches", 0.0) == 0.0
    if max_tard_policy is not None and b_m["max_tardiness_hours"] > float(max_tard_policy) + 1e-6:
        b_feas = False
    if vip_tard_policy is not None and b_m["vip_tardiness_hours"] > float(vip_tard_policy) + 1e-6:
        b_feas = False
    options.append(
        DecisionOption(
            option_id="OPT-3",
            summary=f"维持当前排程基线（加权延误 {b_m['weighted_tardiness_hours']}h，总延误 {b_m['total_tardiness_hours']}h）",
            is_baseline=True,
            feasible=b_feas,
            constraint_violations=([] if b_feas else ["当前排程已突破交期红线约束"]),
            projected_metrics=b_m,
            trade_offs=["无需现场重排工单，但保留既有换型与延误损耗"],
            action_params={"strategy": "current_sequence_baseline"},
        )
    )
    schedule_by_option["OPT-3"] = {**baseline, "optimality_note": "当前排程顺序基线（未优化）"}

    ev_refs = [
        EvidenceRef(
            claim=f"基于 {len(jobs)} 张工单、{len(lines)} 条产线及 {changeover_hours}h 换型时间执行 OR-Tools CP-SAT 确定性求解（种子 {seed}）",
            source="solver://ortools_cp_sat/job_sequencing",
            formula_or_query="CP-SAT AddNoOverlap + AddCircuit(setup_time) minimize weighted_tardiness",
            causal_grade="deterministic_formula",
        )
    ]

    return {
        "options": options,
        "evidence_refs": ev_refs,
        "required_approver_role": "生产计划经理审批",
        "rollback_or_followup": "下发排程单至 MES 后追踪各工单实际完工时间与换型耗时偏差。",
        "ui_schema": {
            "visual_plugin": "schedule_gantt",
            "lines": lines,
            "schedule_by_option": schedule_by_option,
        },
    }


__all__ = [
    "seq_check_eligibility",
    "seq_solve",
]
