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
    evaluate_vectorized_constraints,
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
    elif kind == "lognormal":
        sigma = max(1e-6, float(dist.std))
        draw = math.exp(rng.gauss(float(dist.mean), sigma)) - 1.0
        if dist.low is not None:
            draw = max(dist.low, draw)
        if dist.high is not None:
            draw = min(dist.high, draw)
    else:
        draw = rng.gauss(dist.mean, max(0.0, dist.std))
        if dist.low is not None:
            draw = max(dist.low, draw)
        if dist.high is not None:
            draw = min(dist.high, draw)

    if dist.apply_mode == "relative":
        return base_val * (1.0 + draw)
    return base_val + draw


def _norm_cdf_vec(z: Any) -> Any:
    """快速确定性标准正态 CDF（Abramowitz & Stegun 7.1.26 误差 < 1.5e-7），用于高斯 Copula 相关抽样。"""
    import numpy as np

    x = z / math.sqrt(2.0)
    sign = np.where(x >= 0.0, 1.0, -1.0)
    ax = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * ax)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t) * np.exp(-ax * ax)
    erf_x = sign * y
    return np.clip(0.5 * (1.0 + erf_x), 1e-12, 1.0 - 1e-12)


def _sample_stress_arrays_numpy(
    dists: Sequence[StressDistributionSpec],
    assumptions: Mapping[str, Any],
    *,
    n: int,
    np_rng: Any,
    correlations: Any = None,
) -> dict[str, Any]:
    """生成长度 `n` 的批量随机外生情景数组（支持 normal / lognormal / uniform / triangular 与 Cholesky 相关性矩阵）。"""
    import numpy as np

    k = len(dists)
    if k == 0:
        return {}

    # 构造相关标准正态矩阵 Z (n, k)
    z_raw = np_rng.standard_normal(size=(n, k))
    corr_mat = np.eye(k, dtype=np.float64)
    if correlations:
        idx_map = {d.variable: i for i, d in enumerate(dists)}
        pairs: list[tuple[str, str, float]] = []
        if isinstance(correlations, list):
            for item in correlations:
                if isinstance(item, Mapping):
                    va = str(item.get("var_a") or item.get("a") or "").strip()
                    vb = str(item.get("var_b") or item.get("b") or "").strip()
                    try:
                        rho = float(item.get("rho", item.get("correlation", 0.0)))
                    except (TypeError, ValueError):
                        rho = 0.0
                    if va and vb:
                        pairs.append((va, vb, rho))
        elif isinstance(correlations, Mapping):
            for key, rho_v in correlations.items():
                if ":" in str(key):
                    va, vb = str(key).split(":", 1)
                    try:
                        pairs.append((va.strip(), vb.strip(), float(rho_v)))
                    except (TypeError, ValueError):
                        pass
        for va, vb, rho in pairs:
            ia = idx_map.get(va)
            ib = idx_map.get(vb)
            if ia is not None and ib is not None and ia != ib:
                clamped = max(-0.95, min(0.95, rho))
                corr_mat[ia, ib] = clamped
                corr_mat[ib, ia] = clamped
        if not np.allclose(corr_mat, np.eye(k)):
            try:
                chol = np.linalg.cholesky(corr_mat)
                z_raw = z_raw @ chol.T
            except np.linalg.LinAlgError:
                # 轻微对角正则确保半正定
                eigvals, eigvecs = np.linalg.eigh(corr_mat)
                eigvals = np.maximum(eigvals, 1e-6)
                psd = (eigvecs * eigvals) @ eigvecs.T
                d_inv = 1.0 / np.sqrt(np.diag(psd))
                psd = psd * np.outer(d_inv, d_inv)
                chol = np.linalg.cholesky(psd)
                z_raw = z_raw @ chol.T

    out: dict[str, Any] = {}
    for i, sd in enumerate(dists):
        zi = z_raw[:, i]
        base_v = float(assumptions.get(sd.variable, 0.0))
        kind = (sd.kind or "normal").lower()
        if kind == "uniform":
            lo = sd.low if sd.low is not None else (sd.mean - sd.std)
            hi = sd.high if sd.high is not None else (sd.mean + sd.std)
            u = _norm_cdf_vec(zi)
            draw = lo + u * (hi - lo)
        elif kind == "triangular":
            lo = sd.low if sd.low is not None else (sd.mean - sd.std)
            hi = sd.high if sd.high is not None else (sd.mean + sd.std)
            md = sd.mode if sd.mode is not None else sd.mean
            md = max(lo, min(hi, md))
            u = _norm_cdf_vec(zi)
            span = max(1e-12, hi - lo)
            fc = (md - lo) / span
            draw = np.where(
                u < fc,
                lo + np.sqrt(np.maximum(0.0, u * span * max(1e-12, md - lo))),
                hi - np.sqrt(np.maximum(0.0, (1.0 - u) * span * max(1e-12, hi - md))),
            )
        elif kind == "lognormal":
            sigma = max(1e-6, float(sd.std))
            draw = np.exp(float(sd.mean) + sigma * zi) - 1.0
            if sd.low is not None:
                draw = np.maximum(sd.low, draw)
            if sd.high is not None:
                draw = np.minimum(sd.high, draw)
        else:
            draw = float(sd.mean) + max(0.0, float(sd.std)) * zi
            if sd.low is not None:
                draw = np.maximum(sd.low, draw)
            if sd.high is not None:
                draw = np.minimum(sd.high, draw)

        if sd.apply_mode == "relative":
            out[sd.variable] = base_v * (1.0 + draw)
        else:
            out[sd.variable] = base_v + draw
    return out


def _run_vectorized_monte_carlo(
    spec: DecisionMethodSpec,
    options: Sequence[DecisionOption],
    *,
    facts: dict[str, Any],
    policy: dict[str, Any],
    assumptions: dict[str, Any],
    objectives: Sequence[ObjectiveSpec],
    hard_constraints: Sequence[str],
    extra_ctx: Mapping[str, Any],
    stress_dists: Sequence[StressDistributionSpec],
    mc_trials: int,
    seed: int,
    correlations: Any = None,
    on_progress: Any = None,
) -> tuple[
    dict[str, float],
    dict[str, float],
    dict[str, dict[str, dict[str, float]]],
    dict[str, dict[str, dict[str, float]]],
    dict[str, dict[str, Any]],
    int,
]:
    """高速 NumPy 向量化十万级蒙特卡洛压力测试（支持分块降内存、VaR95/CVaR95、胜出概率与直方图）。"""
    import numpy as np

    np_rng = np.random.default_rng(seed)
    primary_obj = max(objectives, key=lambda o: o.weight) if objectives else None
    primary_metric = primary_obj.name if primary_obj else None
    primary_dir = primary_obj.direction if primary_obj else "maximize"

    active_opts = [o for o in options if not o.is_baseline and o.action_params]
    breach_probs: dict[str, float] = {}
    win_probs: dict[str, float] = {}
    percentiles: dict[str, dict[str, dict[str, float]]] = {}
    tail_risks: dict[str, dict[str, dict[str, float]]] = {}
    histograms: dict[str, dict[str, Any]] = {}

    for o in options:
        if o.is_baseline:
            breach_probs[o.option_id] = 0.0

    if not active_opts or spec.vectorized_model_fn is None or mc_trials <= 0:
        return breach_probs, win_probs, percentiles, tail_risks, histograms, 0

    chunk_size = 100_000
    total_done = 0
    # 累计统计结构：分块收集（<= 500k float64 对单个主指标仅 4MB，可精确算分位数、CVaR 与直方图）
    all_metrics_by_opt: dict[str, dict[str, list[Any]]] = {o.option_id: {} for o in active_opts}
    breach_counts: dict[str, int] = {o.option_id: 0 for o in active_opts}
    win_counts: dict[str, int] = {o.option_id: 0 for o in active_opts}
    baseline_opt = next((o for o in options if o.is_baseline), None)
    if baseline_opt is not None:
        win_counts[baseline_opt.option_id] = 0
    baseline_primary = (
        float(baseline_opt.projected_metrics.get(primary_metric, 0.0))
        if (baseline_opt is not None and primary_metric)
        else 0.0
    )

    n_chunks = max(1, (mc_trials + chunk_size - 1) // chunk_size)
    for c_idx in range(n_chunks):
        cur_n = min(chunk_size, mc_trials - total_done)
        if cur_n <= 0:
            break
        shock_arrays = _sample_stress_arrays_numpy(
            stress_dists,
            assumptions,
            n=cur_n,
            np_rng=np_rng,
            correlations=correlations,
        )

        # Common Random Numbers：同一情景批次上横向比较所有候选方案的胜出概率
        best_score = np.full(
            cur_n,
            baseline_primary if primary_dir == "maximize" else -baseline_primary,
            dtype=np.float64,
        )
        winner_idx = np.full(cur_n, -1, dtype=np.int32)  # -1 表示基线方案胜出（所有行动方案均不如基线或违约）

        for opt_idx, opt in enumerate(active_opts):
            vec_metrics = spec.vectorized_model_fn(opt.action_params, facts, policy, assumptions, shock_arrays)
            ctx_vec: dict[str, Any] = {**extra_ctx, **vec_metrics}
            feas_mask = evaluate_vectorized_constraints(hard_constraints, ctx_vec, cur_n)
            breach_counts[opt.option_id] += int(cur_n - int(np.count_nonzero(feas_mask)))

            for mk, arr in vec_metrics.items():
                arr_f = np.asarray(arr, dtype=np.float64)
                all_metrics_by_opt[opt.option_id].setdefault(mk, []).append(arr_f)

            if primary_metric and primary_metric in vec_metrics:
                pm_arr = np.asarray(vec_metrics[primary_metric], dtype=np.float64)
                score_arr = pm_arr if primary_dir == "maximize" else -pm_arr
                better = np.logical_and(feas_mask, np.logical_and(np.isfinite(score_arr), score_arr > best_score))
                best_score = np.where(better, score_arr, best_score)
                winner_idx = np.where(better, opt_idx, winner_idx)

        for opt_idx, opt in enumerate(active_opts):
            win_counts[opt.option_id] += int(np.count_nonzero(winner_idx == opt_idx))
        if baseline_opt is not None:
            win_counts[baseline_opt.option_id] += int(np.count_nonzero(winner_idx == -1))

        total_done += cur_n
        if callable(on_progress):
            try:
                on_progress(total_done, mc_trials, f"已完成 {total_done:,} / {mc_trials:,} 次向量化情景仿真")
            except Exception:  # noqa: BLE001
                pass

    if total_done <= 0:
        return breach_probs, win_probs, percentiles, tail_risks, histograms, 0

    for opt in active_opts:
        oid = opt.option_id
        breach_probs[oid] = round(breach_counts[oid] / total_done, 4)
        win_probs[oid] = round(win_counts[oid] / total_done, 4)
        opt_pcts: dict[str, dict[str, float]] = {}
        opt_tail: dict[str, dict[str, float]] = {}
        for mk, chunks in all_metrics_by_opt[oid].items():
            full = np.concatenate(chunks) if len(chunks) > 1 else chunks[0]
            finite = full[np.isfinite(full)]
            if finite.size == 0:
                continue
            qs = np.quantile(finite, [0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95])
            p05, p10, p25, p50, p75, p90, p95 = [round(float(v), 6) for v in qs]
            opt_pcts[mk] = {
                "p05": p05,
                "p10": p10,
                "p25": p25,
                "p50": p50,
                "p75": p75,
                "p90": p90,
                "p95": p95,
            }
            # 尾部风险（按优化方向确定最差 5% 尾区：maximize 看下尾 <= p05；minimize 看上尾 >= p95）
            is_min_metric = any(o.name == mk and o.direction == "minimize" for o in objectives)
            if is_min_metric:
                tail_slice = finite[finite >= p95]
                var95 = p95
            else:
                tail_slice = finite[finite <= p05]
                var95 = p05
            cvar95 = round(float(np.mean(tail_slice)), 6) if tail_slice.size > 0 else var95
            opt_tail[mk] = {
                "mean": round(float(np.mean(finite)), 6),
                "std": round(float(np.std(finite)), 6),
                "p05": p05,
                "p95": p95,
                "var95": var95,
                "cvar95": cvar95,
            }
            if primary_metric and mk == primary_metric:
                # 裁剪极端 0.2% 离群点生成平滑 20-bin 直方图，确保可视化清晰
                lo_edge, hi_edge = float(np.quantile(finite, 0.002)), float(np.quantile(finite, 0.998))
                if math.isclose(lo_edge, hi_edge, abs_tol=1e-9):
                    lo_edge -= 0.5
                    hi_edge += 0.5
                counts, edges = np.histogram(finite, bins=20, range=(lo_edge, hi_edge))
                histograms[oid] = {
                    "metric": mk,
                    "edges": [round(float(e), 4) for e in edges],
                    "counts": [int(c) for c in counts],
                    "total": int(finite.size),
                    "p05": p05,
                    "p50": p50,
                    "p95": p95,
                    "mean": opt_tail[mk]["mean"],
                }
        percentiles[oid] = opt_pcts
        tail_risks[oid] = opt_tail

    if baseline_opt is not None:
        win_probs[baseline_opt.option_id] = round(win_counts[baseline_opt.option_id] / total_done, 4)

    return breach_probs, win_probs, percentiles, tail_risks, histograms, total_done * len(active_opts)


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
    on_progress: Any = None,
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
    win_probs: dict[str, float] = {}
    percentiles: dict[str, dict[str, dict[str, float]]] = {}
    tail_risks: dict[str, dict[str, dict[str, float]]] = {}
    histograms: dict[str, dict[str, Any]] = {}
    raw_mc_trials = cfg.get("mc_trials") if cfg.get("mc_trials") is not None else cfg.get("monte_carlo_trials")
    mc_trials = int(raw_mc_trials if raw_mc_trials is not None else (120 if mode in ("auto", "monte_carlo", "lhs", "grid", "optimize") else 0))
    mc_trials = max(0, min(500_000, mc_trials))
    used_vectorized = False
    mc_eval_count = 0

    if not budget.exhausted and stress_dists and mc_trials > 0 and (spec.vectorized_model_fn is not None or spec.forward_model_fn is not None):
        has_numpy = False
        if spec.vectorized_model_fn is not None:
            try:
                import numpy as _np  # noqa: F401

                has_numpy = True
            except ImportError:
                has_numpy = False

        if has_numpy and spec.vectorized_model_fn is not None:
            active_opt_n = max(1, sum(1 for o in options if not o.is_baseline and o.action_params))
            if cfg.get("max_evaluations") is not None:
                rem_budget = max(0, budget.max_evaluations - budget.evaluations)
                max_allowed_trials = rem_budget // active_opt_n
                if max_allowed_trials < mc_trials:
                    mc_trials = max_allowed_trials
                    budget.exhausted = True
            if mc_trials > 0:
                used_vectorized = True
                engine_parts.append("vectorized_monte_carlo")
                for sd in stress_dists:
                    added_assumptions.append(
                        AssumptionItem(
                            key=f"stress_dist.{sd.variable}",
                            label=f"压力测试分布：{sd.label}",
                            value={"kind": sd.kind, "mean": sd.mean, "std": sd.std, "low": sd.low, "high": sd.high},
                            editable=False,
                            causal_grade="explicit_assumption",
                            note=f"固定随机种子 {seed} 下执行 {mc_trials:,} 次向量化确定性重算（不可控环境扰动）",
                        )
                    )
                (
                    breach_probs,
                    win_probs,
                    percentiles,
                    tail_risks,
                    histograms,
                    mc_eval_count,
                ) = _run_vectorized_monte_carlo(
                    spec,
                    options,
                    facts=facts,
                    policy=policy,
                    assumptions=assumptions,
                    objectives=objectives,
                    hard_constraints=hard_constraints,
                    extra_ctx=extra_ctx,
                    stress_dists=stress_dists,
                    mc_trials=mc_trials,
                    seed=seed,
                    correlations=cfg.get("correlations"),
                    on_progress=on_progress or cfg.get("_on_progress"),
                )
        elif spec.forward_model_fn is not None:
            engine_parts.append("monte_carlo")
            scalar_trials = min(mc_trials, 5000)
            for sd in stress_dists:
                added_assumptions.append(
                    AssumptionItem(
                        key=f"stress_dist.{sd.variable}",
                        label=f"压力测试分布：{sd.label}",
                        value={"kind": sd.kind, "mean": sd.mean, "std": sd.std, "low": sd.low, "high": sd.high},
                        editable=False,
                        causal_grade="explicit_assumption",
                        note=f"固定随机种子 {seed} 下执行 {scalar_trials:,} 次确定性重算（不可控环境扰动）",
                    )
                )

            scenarios: list[dict[str, float]] = []
            for _ in range(scalar_trials):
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
                            "p05": _percentile(sv, 0.05),
                            "p10": _percentile(sv, 0.10),
                            "p50": _percentile(sv, 0.50),
                            "p90": _percentile(sv, 0.90),
                            "p95": _percentile(sv, 0.95),
                        }
                    percentiles[opt.option_id] = opt_pcts
            mc_trials = scalar_trials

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
        evaluations=budget.evaluations + mc_eval_count,
        mc_trials=mc_trials if (used_vectorized or breach_probs) else 0,
        vectorized=used_vectorized,
        feasible_count=feasible_total,
        pareto_count=pareto_selected or sum(1 for o in options if o.feasible and not o.is_baseline),
        budget_exhausted=budget.exhausted,
        elapsed_ms=budget.elapsed_ms(),
        breach_probability_by_option=breach_probs,
        win_probability_by_option=win_probs,
        percentiles_by_option=percentiles,
        tail_risk_by_option=tail_risks,
        histograms_by_option=histograms,
        safety_margins=safety_margins,
        minimal_fixes=minimal_fixes,
        tornado_sensitivity=tornado[:10],
    )
    return options, summary, added_assumptions
