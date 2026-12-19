"""13d. `decision.simulation` — 有界模拟层（Bounded Simulation Layer）与不可行最小修复反推。

覆盖 4 类确定性模拟模式 + 不可行方案最小修复建议（Guardrail #1）：
1. **决策空间采样（Grid / Latin Hypercube Sampling）**：避免高维笛卡尔积组合爆炸，经三段式漏斗压缩为 <=3 个帕累托代表方案；
2. **不确定性压力测试（Fixed-Seed Monte Carlo）**：固定确定性种子评估 P10 / P50 / P90 与硬红线违约概率（`breach_probability`）；
3. **临界边界探测（Safeguarded Bisection Goal-Seek）**：精确定位单个方案可承受的最大外生漂移安全边际（`safety_margins[]`）与 Tornado 敏感性排序；
4. **不可行最小修复建议（Counterfactual Feasibility Fixes）**：针对每个 `feasible=false` 或 `REFUSED` 方案，确定性反推恢复可行所需的最小动作调参幅度（`minimal_fixes[]`）。
"""
from __future__ import annotations

import hashlib
import itertools
import math
import random
import time
from typing import Any, Mapping, Sequence

from agentlab_harness.decision.constraints import (
    compute_constraint_slack,
    evaluate_hard_constraints,
    select_pareto_representatives,
)
from agentlab_harness.decision.methods import (
    DecisionMethodSpec,
    StressDistributionSpec,
    TunableParamSpec,
)
from agentlab_harness.decision.schema import (
    AssumptionItem,
    CounterfactualFix,
    DecisionOption,
    ObjectiveSpec,
    SafetyMargin,
    SimulationSummary,
)


def derive_seed(request_id: str, explicit_seed: int | None = None) -> int:
    """由 `request_id` 派生稳定确定性整数种子，保证同输入任意时刻重放结果逐位一致。"""
    if explicit_seed is not None:
        return int(explicit_seed) & 0x7FFFFFFF
    digest = hashlib.sha256(str(request_id or "default-decision-seed").encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


class _Budget:
    def __init__(self, *, max_evaluations: int = 2000, timeout_ms: int = 5000) -> None:
        self.max_evaluations = max(10, int(max_evaluations))
        self.timeout_ms = max(100, int(timeout_ms))
        self.evaluations = 0
        self.started = time.monotonic()
        self.exhausted = False

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def consume(self) -> bool:
        if self.evaluations >= self.max_evaluations or self.elapsed_ms() >= self.timeout_ms:
            self.exhausted = True
            return False
        self.evaluations += 1
        return True


def _snap_param(val: float, spec: TunableParamSpec) -> float:
    clamped = min(spec.max_value, max(spec.min_value, float(val)))
    if spec.step and spec.step > 0:
        steps = round((clamped - spec.min_value) / spec.step)
        clamped = min(spec.max_value, max(spec.min_value, spec.min_value + steps * spec.step))
    if spec.is_integer:
        return float(int(round(clamped)))
    return round(clamped, 6)


def _sample_action_points(
    params: Sequence[TunableParamSpec],
    *,
    mode: str,
    n_samples: int,
    rng: random.Random,
) -> list[dict[str, float]]:
    if not params:
        return []
    # 低维且组合数可控时支持网格，否则一律走拉丁超立方（LHS）防组合爆炸
    if mode == "grid" and len(params) <= 3:
        axes: list[list[float]] = []
        per_dim = max(2, int(round(n_samples ** (1.0 / len(params)))))
        for p in params:
            if math.isclose(p.max_value, p.min_value):
                axes.append([p.min_value])
            else:
                pts = [
                    _snap_param(p.min_value + (p.max_value - p.min_value) * i / max(1, per_dim - 1), p)
                    for i in range(per_dim)
                ]
                axes.append(sorted(set(pts)))
        combos = list(itertools.product(*axes))[:n_samples]
        return [{p.name: combo[idx] for idx, p in enumerate(params)} for combo in combos]

    # 拉丁超立方采样（LHS）：每个维度均分为 n_samples 桶并独立洗牌，保证高维空间均匀覆盖
    n = max(4, int(n_samples))
    columns: dict[str, list[float]] = {}
    for p in params:
        buckets = list(range(n))
        rng.shuffle(buckets)
        span = p.max_value - p.min_value
        col: list[float] = []
        for b in buckets:
            u = (b + rng.random()) / n
            raw = p.min_value + u * span
            col.append(_snap_param(raw, p))
        columns[p.name] = col
    return [{p.name: columns[p.name][i] for p in params} for i in range(n)]


def _sample_stress_value(dist: StressDistributionSpec, base_val: float, rng: random.Random) -> float:
    kind = (dist.kind or "normal").lower()
    if kind == "uniform":
        lo = dist.low if dist.low is not None else (dist.mean - dist.std)
        hi = dist.high if dist.high is not None else (dist.mean + dist.std)
        draw = rng.uniform(lo, hi)
    elif kind == "triangular":
        lo = dist.low if dist.low is not None else (dist.mean - dist.std)
        hi = dist.high if dist.high is not None else (dist.mean + dist.std)
        md = dist.mode if dist.mode is not None else dist.mean
        draw = rng.triangular(lo, hi, md)
    else:
        draw = rng.gauss(dist.mean, max(0.0, dist.std))
        if dist.low is not None:
            draw = max(dist.low, draw)
        if dist.high is not None:
            draw = min(dist.high, draw)

    if dist.apply_mode == "relative":
        return base_val * (1.0 + draw)
    return base_val + draw


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 6)
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 6)


def _min_slack(constraints: Sequence[str], ctx: Mapping[str, Any]) -> tuple[bool, float, str]:
    """返回 `(all_passed, worst_slack, binding_constraint)`。"""
    ok, _, slacks = evaluate_hard_constraints(constraints, ctx)
    if not slacks:
        return ok, (0.0 if ok else -1.0), (str(constraints[0]) if constraints else "")
    binding = min(slacks.items(), key=lambda kv: kv[1])
    return ok, float(binding[1]), str(binding[0])


def compute_minimal_fixes(
    spec: DecisionMethodSpec,
    options: Sequence[DecisionOption],
    *,
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    hard_constraints: Sequence[str],
    budget: _Budget,
) -> list[CounterfactualFix]:
    """护栏 #1：针对每个不可行方案，使用确定性扫描 + 二分法反推单变量最小可行修复建议。"""
    if spec.forward_model_fn is None or not hard_constraints:
        return []
    action_params_specs = [p for p in spec.tunable_params if p.target == "action"]
    if not action_params_specs:
        return []

    fixes: list[CounterfactualFix] = []
    extra_ctx = {
        **{k: v for k, v in facts.items() if isinstance(v, (int, float, bool, str))},
        **{k: v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
        **{f"policy_{k}": v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
    }

    for opt in options:
        if opt.is_baseline or opt.feasible or not opt.action_params:
            continue
        for p in action_params_specs:
            if p.name not in opt.action_params or budget.exhausted:
                continue
            try:
                cur_val = float(opt.action_params[p.name])
            except (TypeError, ValueError):
                continue

            def _eval_at(x: float) -> tuple[bool, float, str]:
                if not budget.consume():
                    return False, -1e9, ""
                cand_act = {**opt.action_params, p.name: float(int(round(x))) if p.is_integer else x}
                res = spec.forward_model_fn(cand_act, facts, policy, assumptions)  # type: ignore[misc]
                metrics = res.get("projected_metrics") or {}
                return _min_slack(hard_constraints, {**extra_ctx, **metrics})

            # 在 [min_value, max_value] 上向两侧各做粗扫，寻找距离 cur_val 最近的可行边界点
            cur_ok, _, orig_binding = _eval_at(cur_val)
            if cur_ok:
                continue

            best_bracket: tuple[float, float, str] | None = None
            for direction_end in (p.max_value, p.min_value):
                if math.isclose(direction_end, cur_val, abs_tol=1e-9):
                    continue
                grid_n = 12
                prev_x = cur_val
                for step_i in range(1, grid_n + 1):
                    if budget.exhausted:
                        break
                    probe_x = cur_val + (direction_end - cur_val) * (step_i / grid_n)
                    ok, _, _ = _eval_at(probe_x)
                    if ok:
                        # 在 [prev_x (infeasible), probe_x (feasible)] 间做二分精确定位最小调幅
                        lo_bad, hi_good = prev_x, probe_x
                        for _ in range(18):
                            if budget.exhausted or abs(hi_good - lo_bad) <= max(1e-4, abs(p.max_value - p.min_value) * 1e-4):
                                break
                            mid = 0.5 * (lo_bad + hi_good)
                            m_ok, _, _ = _eval_at(mid)
                            if m_ok:
                                hi_good = mid
                            else:
                                lo_bad = mid
                        if p.is_integer:
                            req_x = float(int(math.ceil(hi_good)) if hi_good > cur_val else int(math.floor(hi_good)))
                        else:
                            req_x = round(hi_good, 2)
                            r_ok_tmp, _, _ = _eval_at(req_x)
                            if not r_ok_tmp:
                                req_x = round(math.ceil(hi_good * 100.0) / 100.0 if hi_good > cur_val else math.floor(hi_good * 100.0) / 100.0, 2)
                        # 取整后复验一次，确保严格可行
                        r_ok, _, _ = _eval_at(req_x)
                        if not r_ok:
                            req_x = float(int(round(probe_x))) if p.is_integer else round(probe_x, 4)
                        dist = abs(req_x - cur_val)
                        if best_bracket is None or dist < abs(best_bracket[0] - cur_val):
                            best_bracket = (req_x, dist, orig_binding or hard_constraints[0])
                        break
                    prev_x = probe_x

            if best_bracket is not None:
                req_val, _, repaired = best_bracket
                delta = round(req_val - cur_val, 4)
                delta_pct = round((delta / cur_val) * 100.0, 2) if abs(cur_val) > 1e-9 else None
                verb = "提高至 >=" if delta > 0 else "下调至 <="
                unit_suffix = f" {p.unit}" if p.unit else ""
                fixes.append(
                    CounterfactualFix(
                        option_id=opt.option_id,
                        variable=p.name,
                        label=p.label or p.name,
                        current_value=round(cur_val, 4),
                        required_value=round(req_val, 4),
                        delta=delta,
                        delta_pct=delta_pct,
                        constraint_repaired=repaired,
                        summary=f"将「{p.label or p.name}」从 {cur_val:g}{unit_suffix} {verb} {req_val:g}{unit_suffix}，即可满足硬约束 `{repaired}`",
                    )
                )
    return fixes


def probe_safety_margins(
    spec: DecisionMethodSpec,
    options: Sequence[DecisionOption],
    *,
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    hard_constraints: Sequence[str],
    primary_metric: str | None,
    budget: _Budget,
) -> tuple[list[SafetyMargin], list[dict[str, Any]]]:
    """模式 3：Goal-Seek 临界安全边际探测 + Tornado 龙卷风敏感性排序。"""
    if spec.forward_model_fn is None or not hard_constraints:
        return [], []
    env_specs = [p for p in spec.tunable_params if p.target == "assumption"]
    if not env_specs:
        # 从 stress_distributions 推导可探测外生变量
        for sd in spec.stress_distributions:
            lo = sd.low if sd.low is not None else -max(0.15, abs(sd.std) * 4.0)
            hi = sd.high if sd.high is not None else max(0.25, abs(sd.std) * 6.0)
            env_specs.append(
                TunableParamSpec(
                    name=sd.variable,
                    label=sd.label,
                    min_value=lo,
                    max_value=hi,
                    unit="%" if sd.variable.endswith("_pct") else "",
                    target="assumption",
                )
            )
    if not env_specs:
        return [], []

    extra_ctx = {
        **{k: v for k, v in facts.items() if isinstance(v, (int, float, bool, str))},
        **{k: v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
        **{f"policy_{k}": v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
    }
    margins: list[SafetyMargin] = []
    tornado: list[dict[str, Any]] = []

    feasible_actions = [o for o in options if o.feasible and not o.is_baseline and o.action_params][:3]
    for opt in feasible_actions:
        for p in env_specs:
            if budget.exhausted:
                break
            base_v = float(assumptions.get(p.name, 0.0))

            def _eval_env(x: float) -> tuple[bool, float, str, dict[str, float]]:
                if not budget.consume():
                    return False, -1e9, "", {}
                res = spec.forward_model_fn(opt.action_params, facts, policy, {**assumptions, p.name: x})  # type: ignore[misc]
                metrics = res.get("projected_metrics") or {}
                ok, slk, bnd = _min_slack(hard_constraints, {**extra_ctx, **metrics})
                return ok, slk, bnd, metrics

            # 计算单变量 Tornado 敏感度（上下界对主指标的影响跨度）
            _, _, _, m_lo = _eval_env(p.min_value)
            _, _, _, m_hi = _eval_env(p.max_value)
            if primary_metric and primary_metric in m_lo and primary_metric in m_hi:
                span = round(abs(float(m_hi[primary_metric]) - float(m_lo[primary_metric])), 6)
                tornado.append(
                    {
                        "option_id": opt.option_id,
                        "variable": p.name,
                        "label": p.label or p.name,
                        "metric": primary_metric,
                        "low_input": p.min_value,
                        "high_input": p.max_value,
                        "low_output": round(float(m_lo[primary_metric]), 6),
                        "high_output": round(float(m_hi[primary_metric]), 6),
                        "impact_span": span,
                    }
                )

            # 向高风险方向扫描并二分定位首次击穿红线的临界阈值
            found_margin: SafetyMargin | None = None
            for end_v in (p.max_value, p.min_value):
                if math.isclose(end_v, base_v, abs_tol=1e-9) or budget.exhausted:
                    continue
                ok_end, _, bnd_end, _ = _eval_env(end_v)
                if ok_end:
                    continue
                lo_ok, hi_bad = base_v, end_v
                binding_c = bnd_end
                for _ in range(16):
                    if budget.exhausted or abs(hi_bad - lo_ok) <= max(1e-4, abs(p.max_value - p.min_value) * 1e-4):
                        break
                    mid = 0.5 * (lo_ok + hi_bad)
                    m_ok, _, m_bnd, _ = _eval_env(mid)
                    if m_ok:
                        lo_ok = mid
                    else:
                        hi_bad = mid
                        if m_bnd:
                            binding_c = m_bnd
                drift = round(lo_ok - base_v, 4)
                drift_pct = round(drift * 100.0, 2) if p.name.endswith("_pct") else (
                    round((drift / base_v) * 100.0, 2) if abs(base_v) > 1e-9 else None
                )
                sign_text = f"{drift_pct:+.2f}%" if drift_pct is not None else f"{drift:+.4g}"
                cand_margin = SafetyMargin(
                    option_id=opt.option_id,
                    variable=p.name,
                    label=p.label or p.name,
                    baseline_value=round(base_v, 4),
                    breach_threshold=round(lo_ok, 4),
                    max_drift=drift,
                    max_drift_pct=drift_pct,
                    binding_constraint=binding_c,
                    summary=f"方案 {opt.option_id} 在「{p.label or p.name}」变化 {sign_text} 以内仍满足 `{binding_c}`",
                )
                if found_margin is None or abs(drift) < abs(found_margin.max_drift or 1e9):
                    found_margin = cand_margin
            if found_margin is not None:
                margins.append(found_margin)

    tornado.sort(key=lambda item: float(item.get("impact_span") or 0.0), reverse=True)
    return margins, tornado


def run_bounded_simulation(
    spec: DecisionMethodSpec,
    base_options: list[DecisionOption],
    *,
    request_id: str,
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    objectives: Sequence[ObjectiveSpec],
    hard_constraints: Sequence[str],
    sim_config: Mapping[str, Any] | None = None,
) -> tuple[list[DecisionOption], SimulationSummary, list[AssumptionItem]]:
    """统一有界模拟编排入口：
    - 可选执行决策空间 LHS/Grid 探索（将新增帕累托前沿代表方案合并进候选集）；
    - 对所有非基线方案执行固定种子蒙特卡洛压力测试（计算红线违约概率与 P10/P50/P90）；
    - 自动探测可行方案的临界安全边际 + Tornado 敏感性排序；
    - 自动为全部不可行方案反推最小修复建议（Counterfactual Fixes）。
    """
    cfg = dict(sim_config or {})
    mode = str(cfg.get("mode") or "auto").lower()
    seed = derive_seed(request_id, cfg.get("seed"))
    rng = random.Random(seed)
    budget = _Budget(
        max_evaluations=int(cfg.get("max_evaluations") or 2000),
        timeout_ms=int(cfg.get("timeout_ms") or 5000),
    )

    options = list(base_options)
    added_assumptions: list[AssumptionItem] = []
    engine_parts: list[str] = []
    feasible_sampled = 0
    pareto_selected = 0

    extra_ctx = {
        **{k: v for k, v in facts.items() if isinstance(v, (int, float, bool, str))},
        **{k: v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
        **{f"policy_{k}": v for k, v in policy.items() if isinstance(v, (int, float, bool, str))},
    }

    # 1. 决策空间采样（仅当显式开启 explore_action_space 或 mode in ("grid", "lhs", "optimize") 且方法提供前向模型时）
    explore_space = bool(cfg.get("explore_action_space", False)) or mode in ("grid", "lhs", "optimize")
    action_specs = [p for p in spec.tunable_params if p.target == "action"]
    if explore_space and spec.forward_model_fn is not None and action_specs:
        n_samples = int(cfg.get("n_samples") or 80)
        sample_mode = "grid" if mode == "grid" else "lhs"
        engine_parts.append(sample_mode)
        points = _sample_action_points(action_specs, mode=sample_mode, n_samples=n_samples, rng=rng)
        sampled_opts: list[DecisionOption] = []
        for idx, pt in enumerate(points, start=1):
            if not budget.consume():
                break
            eval_res = spec.forward_model_fn(pt, facts, policy, assumptions)
            metrics = {k: float(v) for k, v in (eval_res.get("projected_metrics") or {}).items()}
            ok, viols, _ = evaluate_hard_constraints(hard_constraints, {**extra_ctx, **metrics})
            if ok:
                feasible_sampled += 1
            param_desc = ", ".join(f"{k}={v:g}" for k, v in pt.items())
            sampled_opts.append(
                DecisionOption(
                    option_id=f"SIM-{idx}",
                    summary=f"有界模拟探索方案（{param_desc}）",
                    is_baseline=False,
                    feasible=ok,
                    constraint_violations=viols,
                    projected_metrics=metrics,
                    trade_offs=["由有界模拟层在约束空间中采样并经帕累托前沿筛选生成"],
                    action_params=dict(pt),
                    resource_claims=list(eval_res.get("resource_claims") or []),
                )
            )

        max_reps = max(1, min(5, int(cfg.get("max_pareto_representatives") or 3)))
        reps = select_pareto_representatives(sampled_opts, objectives, max_representatives=max_reps)
        pareto_selected = len(reps)
        existing_param_sigs = {tuple(sorted(o.action_params.items())) for o in options if o.action_params}
        sim_counter = 1
        for rep in reps:
            sig = tuple(sorted(rep.action_params.items()))
            if sig in existing_param_sigs:
                continue
            existing_param_sigs.add(sig)
            rep.option_id = f"OPT-SIM-{sim_counter}"
            sim_counter += 1
            options.append(rep)

    # 2. 固定种子蒙特卡洛压力测试（Action x Uncertainty）
    raw_dists = cfg.get("stress_distributions")
    stress_dists: list[StressDistributionSpec] = []
    if isinstance(raw_dists, list) and raw_dists:
        for item in raw_dists:
            if isinstance(item, StressDistributionSpec):
                stress_dists.append(item)
            elif isinstance(item, Mapping) and item.get("variable"):
                stress_dists.append(
                    StressDistributionSpec(
                        variable=str(item["variable"]),
                        label=str(item.get("label") or item["variable"]),
                        kind=str(item.get("kind") or "normal"),
                        mean=float(item.get("mean", 0.0)),
                        std=float(item.get("std", 0.05)),
                        low=float(item["low"]) if item.get("low") is not None else None,
                        high=float(item["high"]) if item.get("high") is not None else None,
                        mode=float(item["mode"]) if item.get("mode") is not None else None,
                        apply_mode=str(item.get("apply_mode") or "absolute"),
                    )
                )
    elif spec.stress_distributions and cfg.get("run_monte_carlo", True):
        stress_dists = list(spec.stress_distributions)

    breach_probs: dict[str, float] = {}
    percentiles: dict[str, dict[str, dict[str, float]]] = {}
    mc_trials = int(cfg.get("mc_trials") or (120 if mode in ("auto", "monte_carlo", "lhs", "grid", "optimize") else 0))

    if spec.forward_model_fn is not None and stress_dists and mc_trials > 0:
        engine_parts.append("monte_carlo")
        # 将引入的扰动分布显式记入 assumptions（causal_grade = explicit_assumption）
        for sd in stress_dists:
            added_assumptions.append(
                AssumptionItem(
                    key=f"stress_dist.{sd.variable}",
                    label=f"压力测试分布：{sd.label}",
                    value={"kind": sd.kind, "mean": sd.mean, "std": sd.std, "low": sd.low, "high": sd.high},
                    editable=False,
                    causal_grade="explicit_assumption",
                    note=f"固定随机种子 {seed} 下跑 {mc_trials} 次确定性重算（不可控环境扰动）",
                )
            )

        # 为保持所有候选方案在完全相同的外生情景集（Common Random Numbers）上公平对比，先抽样环境情景矩阵
        scenarios: list[dict[str, float]] = []
        for _ in range(mc_trials):
            sc: dict[str, float] = {}
            for sd in stress_dists:
                base_v = float(assumptions.get(sd.variable, 0.0))
                sc[sd.variable] = _sample_stress_value(sd, base_v, rng)
            scenarios.append(sc)

        for opt in options:
            if opt.is_baseline:
                breach_probs[opt.option_id] = 0.0
                continue
            if not opt.action_params:
                continue
            breaches = 0
            completed = 0
            metric_samples: dict[str, list[float]] = {}
            for sc in scenarios:
                if not budget.consume():
                    break
                res = spec.forward_model_fn(opt.action_params, facts, policy, {**assumptions, **sc})
                metrics = res.get("projected_metrics") or {}
                ok, _, _ = evaluate_hard_constraints(hard_constraints, {**extra_ctx, **metrics})
                if not ok:
                    breaches += 1
                completed += 1
                for mk, mv in metrics.items():
                    if isinstance(mv, (int, float)) and math.isfinite(float(mv)):
                        metric_samples.setdefault(mk, []).append(float(mv))
            if completed > 0:
                breach_probs[opt.option_id] = round(breaches / completed, 4)
                opt_pcts: dict[str, dict[str, float]] = {}
                for mk, vals in metric_samples.items():
                    sv = sorted(vals)
                    opt_pcts[mk] = {
                        "p10": _percentile(sv, 0.10),
                        "p50": _percentile(sv, 0.50),
                        "p90": _percentile(sv, 0.90),
                    }
                percentiles[opt.option_id] = opt_pcts

    # 3. Goal-Seek 临界安全边际 + Tornado 敏感性
    primary_metric = objectives[0].name if objectives else None
    safety_margins: list[SafetyMargin] = []
    tornado: list[dict[str, Any]] = []
    if cfg.get("probe_margins", True) and spec.forward_model_fn is not None and not budget.exhausted:
        safety_margins, tornado = probe_safety_margins(
            spec,
            options,
            facts=facts,
            policy=policy,
            assumptions=assumptions,
            hard_constraints=hard_constraints,
            primary_metric=primary_metric,
            budget=budget,
        )
        if safety_margins or tornado:
            engine_parts.append("goal_seek_margins")

    # 4. 不可行方案最小修复建议（Counterfactual Feasibility Fixes）
    minimal_fixes: list[CounterfactualFix] = []
    if cfg.get("compute_minimal_fixes", True) and spec.forward_model_fn is not None and not budget.exhausted:
        minimal_fixes = compute_minimal_fixes(
            spec,
            options,
            facts=facts,
            policy=policy,
            assumptions=assumptions,
            hard_constraints=hard_constraints,
            budget=budget,
        )
        if minimal_fixes:
            engine_parts.append("counterfactual_fix")

    feasible_total = sum(1 for o in options if o.feasible and not o.is_baseline) + feasible_sampled
    summary = SimulationSummary(
        engine="+".join(dict.fromkeys(engine_parts)) if engine_parts else "deterministic",
        seed=seed,
        evaluations=budget.evaluations,
        feasible_count=feasible_total,
        pareto_count=pareto_selected or sum(1 for o in options if o.feasible and not o.is_baseline),
        budget_exhausted=budget.exhausted,
        elapsed_ms=budget.elapsed_ms(),
        breach_probability_by_option=breach_probs,
        percentiles_by_option=percentiles,
        safety_margins=safety_margins,
        minimal_fixes=minimal_fixes,
        tornado_sensitivity=tornado[:10],
    )
    return options, summary, added_assumptions
