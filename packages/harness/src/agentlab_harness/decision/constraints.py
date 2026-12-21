"""13b. `decision.constraints` — 安全 AST 硬约束求值、帕累托前沿剪枝与多目标排序。

绝不使用 `eval()`，通过受限 Python AST 解释器执行确定性硬约束与 L3 护栏求值，
同时计算连续约束松弛度（slack >= 0 表示可行，slack < 0 表示违约幅度），直接服务于：
- Stage 4 硬约束一票否决（`feasible=false` 严禁被标为推荐）；
- 帕累托非支配前沿排序与代表方案聚类；
- Goal-Seek 安全边际探测与不可行方案的最小修复反推。
"""
from __future__ import annotations

import ast
import math
from typing import Any, Mapping, Sequence

from agentlab_harness.decision.schema import DecisionOption, ObjectiveSpec

def _safe_clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


_SAFE_FUNCS: dict[str, Any] = {
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "clip": _safe_clip,
}


class ConstraintSyntaxError(ValueError):
    """不合法或不安全的约束表达式。"""


def _to_number(val: Any) -> float:
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float)):
        f = float(val)
        if not math.isfinite(f):
            raise ConstraintSyntaxError(f"约束表达式中出现非有限数值：{val}")
        return f
    try:
        f = float(val)
    except (TypeError, ValueError) as exc:
        raise ConstraintSyntaxError(f"无法将 `{val}` 转为有限数值") from exc
    if not math.isfinite(f):
        raise ConstraintSyntaxError(f"约束表达式中出现非有限数值：{val}")
    return f


def _eval_node(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, bool, str)) or node.value is None:
            return node.value
        raise ConstraintSyntaxError(f"不支持的常量类型：{type(node.value).__name__}")
    if isinstance(node, ast.Name):
        if node.id in env:
            val = env[node.id]
            if isinstance(val, (int, float)) and not isinstance(val, bool) and not math.isfinite(float(val)):
                raise ConstraintSyntaxError(f"变量 `{node.id}` 为非有限数值")
            return val
        if node.id == "True":
            return True
        if node.id == "False":
            return False
        raise KeyError(node.id)
    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not bool(operand)
        if isinstance(node.op, ast.UAdd):
            return +_to_number(operand)
        if isinstance(node.op, ast.USub):
            return -_to_number(operand)
        raise ConstraintSyntaxError(f"不支持的一元运算：{type(node.op).__name__}")
    if isinstance(node, ast.BinOp):
        left = _to_number(_eval_node(node.left, env))
        right = _to_number(_eval_node(node.right, env))
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            if right == 0:
                raise ConstraintSyntaxError("约束表达式出现除零错误")
            return left / right
        if isinstance(node.op, ast.FloorDiv):
            if right == 0:
                raise ConstraintSyntaxError("约束表达式出现整除零错误")
            return left // right
        if isinstance(node.op, ast.Mod):
            if right == 0:
                raise ConstraintSyntaxError("约束表达式出现取模零错误")
            return left % right
        if isinstance(node.op, ast.Pow):
            if abs(right) > 20:
                raise ConstraintSyntaxError("幂指数超出安全范围")
            try:
                res = left**right
            except (OverflowError, ValueError, TypeError) as exc:
                raise ConstraintSyntaxError(f"幂运算溢出或非法：{exc}") from exc
            if isinstance(res, float) and not math.isfinite(res):
                raise ConstraintSyntaxError("幂运算结果超出有限数值范围")
            return res
        raise ConstraintSyntaxError(f"不支持的二元运算：{type(node.op).__name__}")
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            for v in node.values:
                if not bool(_eval_node(v, env)):
                    return False
            return True
        if isinstance(node.op, ast.Or):
            for v in node.values:
                if bool(_eval_node(v, env)):
                    return True
            return False
        raise ConstraintSyntaxError(f"不支持的逻辑运算：{type(node.op).__name__}")
    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, env)
            if not _compare_pair(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS or node.keywords:
            raise ConstraintSyntaxError("约束表达式仅允许调用受限数学函数 min/max/abs/round")
        args = [_to_number(_eval_node(a, env)) for a in node.args]
        try:
            if node.func.id == "round" and len(args) == 2:
                return round(args[0], int(args[1]))
            return _SAFE_FUNCS[node.func.id](*args)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConstraintSyntaxError(f"函数 `{node.func.id}` 参数错误：{exc}") from exc
    raise ConstraintSyntaxError(f"禁止的语法节点：{type(node).__name__}")


def _compare_pair(op: ast.cmpop, left: Any, right: Any) -> bool:
    if isinstance(op, ast.Eq):
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
            return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=1e-9)
        return left == right
    if isinstance(op, ast.NotEq):
        return not _compare_pair(ast.Eq(), left, right)
    lv = _to_number(left)
    rv = _to_number(right)
    if isinstance(op, ast.Lt):
        return lv < rv
    if isinstance(op, ast.LtE):
        return lv <= rv + 1e-12
    if isinstance(op, ast.Gt):
        return lv > rv
    if isinstance(op, ast.GtE):
        return lv >= rv - 1e-12
    raise ConstraintSyntaxError(f"不支持的比较运算符：{type(op).__name__}")


def validate_expression_ast(expr: str) -> None:
    """静态遍历检查表达式 AST 节点合法性（不依赖短路求值，阻断隐藏在 RHS 的非法节点）。"""
    clean = str(expr or "").strip()
    if not clean:
        return
    try:
        tree = ast.parse(clean, mode="eval")
    except SyntaxError as exc:
        raise ConstraintSyntaxError(f"表达式语法错误 `{clean}`：{exc.msg}") from exc
    _allowed_nodes = (
        ast.Expression,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.UnaryOp,
        ast.UAdd,
        ast.USub,
        ast.Not,
        ast.BinOp,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.FloorDiv,
        ast.Mod,
        ast.Pow,
        ast.BoolOp,
        ast.And,
        ast.Or,
        ast.Compare,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.Call,
    )
    for node in ast.walk(tree):
        if not isinstance(node, _allowed_nodes):
            raise ConstraintSyntaxError(f"禁止的语法节点：{type(node).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS or node.keywords:
                raise ConstraintSyntaxError("仅允许调用受限数学函数 min/max/abs/round/clip")


def evaluate_expression(expr: str, env: Mapping[str, Any]) -> Any:
    """安全求值约束或护栏表达式。"""
    clean = str(expr or "").strip()
    if not clean:
        return True
    validate_expression_ast(clean)
    try:
        tree = ast.parse(clean, mode="eval")
    except SyntaxError as exc:
        raise ConstraintSyntaxError(f"约束表达式语法错误 `{clean}`：{exc.msg}") from exc
    return _eval_node(tree, env)


def compute_constraint_slack(expr: str, env: Mapping[str, Any]) -> float | None:
    """计算单条硬约束的连续松弛量：`>= 0` 表示满足，`< 0` 表示违约幅度（供 Goal-Seek 精确求根）。"""
    clean = str(expr or "").strip()
    if not clean:
        return 0.0
    try:
        tree = ast.parse(clean, mode="eval")
    except SyntaxError:
        return None
    body = tree.body
    if isinstance(body, ast.Compare) and len(body.ops) == 1:
        try:
            lv = _to_number(_eval_node(body.left, env))
            rv = _to_number(_eval_node(body.comparators[0], env))
        except (KeyError, ConstraintSyntaxError):
            return None
        op = body.ops[0]
        if isinstance(op, (ast.GtE, ast.Gt)):
            return lv - rv
        if isinstance(op, (ast.LtE, ast.Lt)):
            return rv - lv
        if isinstance(op, ast.Eq):
            return -abs(lv - rv)
    return None


def evaluate_hard_constraints(
    constraints: Sequence[str],
    context: Mapping[str, Any],
) -> tuple[bool, list[str], dict[str, float]]:
    """逐条校验硬约束，返回 `(all_passed, violations, slacks)`。"""
    violations: list[str] = []
    slacks: dict[str, float] = {}
    for raw in constraints:
        expr = str(raw or "").strip()
        if not expr:
            continue
        try:
            ok = bool(evaluate_expression(expr, context))
        except KeyError as missing_key:
            violations.append(f"硬约束 `{expr}` 缺少度量字段 `{missing_key.args[0]}`")
            continue
        except (ConstraintSyntaxError, TypeError, OverflowError, ValueError) as exc:
            violations.append(f"硬约束 `{expr}` 求值失败：{exc}")
            continue
        slack = compute_constraint_slack(expr, context)
        if slack is not None:
            slacks[expr] = slack
        if not ok:
            if slack is not None:
                violations.append(f"违反硬约束 `{expr}`（当前差额 {slack:+.4g}）")
            else:
                violations.append(f"违反硬约束 `{expr}`")
    return len(violations) == 0, violations, slacks


def dominates(
    opt_a: DecisionOption,
    opt_b: DecisionOption,
    objectives: Sequence[ObjectiveSpec],
) -> bool:
    """判定方案 A 是否在全部优化目标上帕累托支配方案 B（至少一项严格更优且无一项更差）。"""
    if not objectives:
        return False
    strictly_better = False
    for obj in objectives:
        va = opt_a.projected_metrics.get(obj.name)
        vb = opt_b.projected_metrics.get(obj.name)
        if va is None or vb is None:
            return False
        if obj.direction == "maximize":
            if va < vb - 1e-12:
                return False
            if va > vb + 1e-12:
                strictly_better = True
        else:
            if va > vb + 1e-12:
                return False
            if va < vb - 1e-12:
                strictly_better = True
    return strictly_better


def assign_pareto_ranks(
    options: list[DecisionOption],
    objectives: Sequence[ObjectiveSpec],
) -> list[DecisionOption]:
    """对全部可行方案分配帕累托非支配层级（rank=1 为帕累托前沿），不可行方案 rank=None。"""
    feasible_indices = [i for i, o in enumerate(options) if o.feasible]
    for opt in options:
        opt.pareto_rank = None
    if not feasible_indices:
        return options
    if not objectives:
        for i in feasible_indices:
            options[i].pareto_rank = 1
        return options

    remaining = list(feasible_indices)
    rank = 1
    while remaining:
        front: list[int] = []
        for i in remaining:
            if not any(dominates(options[j], options[i], objectives) for j in remaining if j != i):
                front.append(i)
        if not front:
            front = list(remaining)
        for i in front:
            options[i].pareto_rank = rank
        front_set = set(front)
        remaining = [i for i in remaining if i not in front_set]
        rank += 1
    return options


def score_and_rank_options(
    options: list[DecisionOption],
    objectives: Sequence[ObjectiveSpec],
    hard_constraints: Sequence[str],
    *,
    facts: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    ranking_mode: str = "weighted",
) -> tuple[list[DecisionOption], str | None, str | None]:
    """执行 Stage 4 确定性硬约束复验、相对基线差值计算、帕累托分级与多目标加权排序。

    铁律：
    - 任何违反硬约束的方案强制置 `feasible=False`，绝对禁止成为 `recommended_option_id`；
    - 基线方案（`is_baseline=True`）仍保留其真实指标并参与对比，若业务硬约束仅针对接单行动
      （如“维持现状”无营收导致毛利率=0），则不以业务行动约束否定基线方案的可行性。
    """
    extra_ctx: dict[str, Any] = {}
    if facts:
        for k, v in facts.items():
            if isinstance(v, (int, float, bool, str)):
                extra_ctx[k] = v
    if policy:
        for k, v in policy.items():
            if isinstance(v, (int, float, bool, str)):
                extra_ctx[f"policy_{k}"] = v
                extra_ctx.setdefault(k, v)

    baseline = next((o for o in options if o.is_baseline), None)
    baseline_id = baseline.option_id if baseline is not None else None
    baseline_metrics = dict(baseline.projected_metrics) if baseline is not None else {}

    for opt in options:
        # 基线方案（维持现状 / 不作为）由求解器声明其自身可行性，避免“不接单毛利=0 < 15%”误判基线非法
        if not opt.is_baseline and hard_constraints:
            lever_ctx = {
                str(k): v
                for k, v in (opt.action_params or {}).items()
                if not str(k).startswith("_") and isinstance(v, (int, float, bool, str))
            }
            ctx = {**extra_ctx, **lever_ctx, **opt.projected_metrics}
            ok, eval_violations, _ = evaluate_hard_constraints(hard_constraints, ctx)
            if not ok:
                opt.feasible = False
                for v in eval_violations:
                    if v not in opt.constraint_violations:
                        opt.constraint_violations.append(v)
        elif not opt.feasible and not opt.constraint_violations:
            opt.constraint_violations.append("方案不满足业务硬约束")

        # 相对基线差值
        deltas: dict[str, float] = {}
        for mk, mv in opt.projected_metrics.items():
            if mk in baseline_metrics:
                deltas[mk] = round(float(mv) - float(baseline_metrics[mk]), 6)
        opt.metric_deltas_vs_baseline = deltas

    # 帕累托层级
    assign_pareto_ranks(options, objectives)

    # 归一化加权评分（仅针对可行方案）
    feasible_opts = [o for o in options if o.feasible]
    if not feasible_opts:
        for o in options:
            o.weighted_score = None
        return options, None, baseline_id

    if not objectives:
        for o in options:
            o.weighted_score = 1.0 if o.feasible else None
        non_base = [o for o in feasible_opts if not o.is_baseline]
        rec_id = (non_base[0] if non_base else feasible_opts[0]).option_id
        return options, rec_id, baseline_id

    total_w = sum(max(0.0, float(obj.weight)) for obj in objectives) or 1.0
    ranges: dict[str, tuple[float, float]] = {}
    for obj in objectives:
        vals = [float(o.projected_metrics[obj.name]) for o in feasible_opts if obj.name in o.projected_metrics]
        if vals:
            ranges[obj.name] = (min(vals), max(vals))
        else:
            ranges[obj.name] = (0.0, 0.0)

    for opt in options:
        if not opt.feasible:
            opt.weighted_score = None
            continue
        score = 0.0
        for obj in objectives:
            w = max(0.0, float(obj.weight)) / total_w
            lo, hi = ranges[obj.name]
            raw = opt.projected_metrics.get(obj.name)
            if raw is None:
                norm = 0.0
            elif math.isclose(hi, lo, abs_tol=1e-12):
                norm = 1.0
            else:
                norm = (float(raw) - lo) / (hi - lo)
                if obj.direction == "minimize":
                    norm = 1.0 - norm
            score += w * norm
        opt.weighted_score = round(score, 6)

    if ranking_mode == "lexicographic" and len(objectives) >= 2:
        ordered_objs = sorted(enumerate(objectives), key=lambda pair: (-float(pair[1].weight), pair[0]))

        def _lex_key(o: DecisionOption) -> tuple[Any, ...]:
            parts: list[Any] = []
            for _, obj in ordered_objs:
                raw = float(o.projected_metrics.get(obj.name, 0.0))
                signed = raw if obj.direction == "maximize" else -raw
                parts.append(-round(signed, 6))
            parts.append(o.pareto_rank if o.pareto_rank is not None else 999)
            parts.append(1 if o.is_baseline else 0)
            parts.append(o.option_id)
            return tuple(parts)

        ranked = sorted(feasible_opts, key=_lex_key)
        return options, ranked[0].option_id, baseline_id

    # 优先从可行且帕累托第 1 层的方案里选得分最高者；同分时优先非基线行动方案
    ranked = sorted(
        feasible_opts,
        key=lambda o: (
            -(o.weighted_score if o.weighted_score is not None else -1.0),
            o.pareto_rank if o.pareto_rank is not None else 999,
            1 if o.is_baseline else 0,
            o.option_id,
        ),
    )
    return options, ranked[0].option_id, baseline_id


def select_pareto_representatives(
    candidates: list[DecisionOption],
    objectives: Sequence[ObjectiveSpec],
    *,
    max_representatives: int = 3,
    breach_probs: Mapping[str, float] | None = None,
) -> list[DecisionOption]:
    """三段式漏斗压缩：将大量采样候选压缩为最多 `max_representatives` 个帕累托代表方案
    （利润/主目标优先、均衡推荐、保守抗风险），绝不向用户或 LLM 倾倒千行采样表。"""
    feasible = [c for c in candidates if c.feasible and not c.is_baseline]
    if not feasible:
        return []
    assign_pareto_ranks(feasible, objectives)
    frontier = [c for c in feasible if c.pareto_rank == 1] or feasible
    if len(frontier) <= max_representatives:
        for idx, opt in enumerate(frontier):
            if not opt.strategy_tag:
                opt.strategy_tag = ["balanced", "primary_objective", "conservative"][min(idx, 2)]
        return frontier

    # 计算加权得分以识别均衡推荐
    scored, _, _ = score_and_rank_options(frontier, objectives, [])
    picked: list[DecisionOption] = []
    seen: set[str] = set()

    def _add(opt: DecisionOption, tag: str) -> None:
        if opt.option_id not in seen and len(picked) < max_representatives:
            opt.strategy_tag = tag
            picked.append(opt)
            seen.add(opt.option_id)

    # 1. 均衡推荐（加权总分最高）
    best_balanced = max(scored, key=lambda o: (o.weighted_score or 0.0, -(breach_probs or {}).get(o.option_id, 0.0)))
    _add(best_balanced, "balanced")

    # 2. 主目标优先（权重最高的优化目标极值）
    if objectives:
        primary = max(objectives, key=lambda obj: obj.weight)
        best_primary = max(
            scored,
            key=lambda o: (
                float(o.projected_metrics.get(primary.name, 0.0))
                if primary.direction == "maximize"
                else -float(o.projected_metrics.get(primary.name, 0.0))
            ),
        )
        _add(best_primary, "primary_objective")

    # 3. 保守稳健（压测违约概率最低，或次要目标最优）
    if breach_probs:
        best_safe = min(scored, key=lambda o: (breach_probs.get(o.option_id, 1.0), -(o.weighted_score or 0.0)))
        _add(best_safe, "conservative")
    elif len(objectives) >= 2:
        secondary = sorted(objectives, key=lambda obj: obj.weight, reverse=True)[1]
        best_sec = max(
            scored,
            key=lambda o: (
                float(o.projected_metrics.get(secondary.name, 0.0))
                if secondary.direction == "maximize"
                else -float(o.projected_metrics.get(secondary.name, 0.0))
            ),
        )
        _add(best_sec, "conservative")

    # 若去重后仍不足上限，按加权得分补足差异解
    for cand in sorted(scored, key=lambda o: -(o.weighted_score or 0.0)):
        if len(picked) >= max_representatives:
            break
        _add(cand, "pareto_alt")

    return picked


def evaluate_vectorized_expression(expr: str, env: Mapping[str, Any], n: int) -> Any:
    """使用 NumPy 对安全 AST 表达式执行十万级批量向量化求值（与标量求值共享同一安全边界）。"""
    import numpy as np

    clean = str(expr or "").strip()
    if not clean:
        return np.ones(n, dtype=np.bool_)
    validate_expression_ast(clean)
    try:
        tree = ast.parse(clean, mode="eval")
    except SyntaxError as exc:
        raise ConstraintSyntaxError(f"表达式语法错误 `{clean}`：{exc.msg}") from exc

    def _to_arr(val: Any) -> Any:
        if isinstance(val, np.ndarray):
            return val
        if isinstance(val, bool):
            return np.full(n, 1.0 if val else 0.0, dtype=np.float64)
        if isinstance(val, (int, float)):
            f = float(val)
            if not math.isfinite(f):
                raise ConstraintSyntaxError(f"表达式中出现非有限数值：{val}")
            return np.full(n, f, dtype=np.float64)
        try:
            f = float(val)
        except (TypeError, ValueError) as exc:
            raise ConstraintSyntaxError(f"无法将 `{val}` 转为有限数值") from exc
        if not math.isfinite(f):
            raise ConstraintSyntaxError(f"表达式中出现非有限数值：{val}")
        return np.full(n, f, dtype=np.float64)

    def _eval_vec(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval_vec(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return np.full(n, node.value, dtype=np.bool_)
            if isinstance(node.value, (int, float)):
                return float(node.value)
            if isinstance(node.value, str) or node.value is None:
                return node.value
            raise ConstraintSyntaxError(f"不支持的常量类型：{type(node.value).__name__}")
        if isinstance(node, ast.Name):
            if node.id in env:
                v = env[node.id]
                if isinstance(v, np.ndarray):
                    return v
                return v
            if node.id == "True":
                return np.ones(n, dtype=np.bool_)
            if node.id == "False":
                return np.zeros(n, dtype=np.bool_)
            raise KeyError(node.id)
        if isinstance(node, ast.UnaryOp):
            operand = _eval_vec(node.operand)
            if isinstance(node.op, ast.Not):
                return np.logical_not(np.asarray(operand, dtype=np.bool_))
            if isinstance(node.op, ast.UAdd):
                return +_to_arr(operand)
            if isinstance(node.op, ast.USub):
                return -_to_arr(operand)
            raise ConstraintSyntaxError(f"不支持的一元运算：{type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            left = _to_arr(_eval_vec(node.left))
            right = _to_arr(_eval_vec(node.right))
            with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
                if isinstance(node.op, ast.Add):
                    return left + right
                if isinstance(node.op, ast.Sub):
                    return left - right
                if isinstance(node.op, ast.Mult):
                    return left * right
                if isinstance(node.op, ast.Div):
                    return np.where(np.abs(right) > 1e-15, left / right, np.nan)
                if isinstance(node.op, ast.FloorDiv):
                    return np.where(np.abs(right) > 1e-15, np.floor(left / right), np.nan)
                if isinstance(node.op, ast.Mod):
                    return np.where(np.abs(right) > 1e-15, np.mod(left, right), np.nan)
                if isinstance(node.op, ast.Pow):
                    if np.any(np.abs(right) > 20.0):
                        raise ConstraintSyntaxError("幂指数超出安全范围")
                    return np.power(left, right)
            raise ConstraintSyntaxError(f"不支持的二元运算：{type(node.op).__name__}")
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                acc = np.ones(n, dtype=np.bool_)
                for v in node.values:
                    acc = np.logical_and(acc, np.asarray(_eval_vec(v), dtype=np.bool_))
                return acc
            if isinstance(node.op, ast.Or):
                acc = np.zeros(n, dtype=np.bool_)
                for v in node.values:
                    acc = np.logical_or(acc, np.asarray(_eval_vec(v), dtype=np.bool_))
                return acc
            raise ConstraintSyntaxError(f"不支持的逻辑运算：{type(node.op).__name__}")
        if isinstance(node, ast.Compare):
            left = _eval_vec(node.left)
            acc = np.ones(n, dtype=np.bool_)
            for op, comp in zip(node.ops, node.comparators):
                right = _eval_vec(comp)
                if isinstance(left, str) or isinstance(right, str):
                    if isinstance(op, ast.Eq):
                        step = np.full(n, left == right, dtype=np.bool_)
                    elif isinstance(op, ast.NotEq):
                        step = np.full(n, left != right, dtype=np.bool_)
                    else:
                        raise ConstraintSyntaxError("字符串不支持大小比较")
                else:
                    la = _to_arr(left)
                    ra = _to_arr(right)
                    finite_mask = np.logical_and(np.isfinite(la), np.isfinite(ra))
                    if isinstance(op, ast.Eq):
                        step = np.logical_and(finite_mask, np.isclose(la, ra, rtol=1e-9, atol=1e-9))
                    elif isinstance(op, ast.NotEq):
                        step = np.logical_and(finite_mask, np.logical_not(np.isclose(la, ra, rtol=1e-9, atol=1e-9)))
                    elif isinstance(op, ast.Lt):
                        step = np.logical_and(finite_mask, la < ra)
                    elif isinstance(op, ast.LtE):
                        step = np.logical_and(finite_mask, la <= ra + 1e-12)
                    elif isinstance(op, ast.Gt):
                        step = np.logical_and(finite_mask, la > ra)
                    elif isinstance(op, ast.GtE):
                        step = np.logical_and(finite_mask, la >= ra - 1e-12)
                    else:
                        raise ConstraintSyntaxError(f"不支持的比较运算符：{type(op).__name__}")
                acc = np.logical_and(acc, step)
                left = right
            return acc
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS or node.keywords:
                raise ConstraintSyntaxError("仅允许调用受限数学函数 min/max/abs/round/clip")
            fn = node.func.id
            args = [_to_arr(_eval_vec(a)) for a in node.args]
            if fn == "min":
                res = args[0]
                for a in args[1:]:
                    res = np.minimum(res, a)
                return res
            if fn == "max":
                res = args[0]
                for a in args[1:]:
                    res = np.maximum(res, a)
                return res
            if fn == "abs":
                return np.abs(args[0])
            if fn == "round":
                if len(args) == 2:
                    dec = int(float(args[1][0]))
                    return np.round(args[0], decimals=dec)
                return np.round(args[0])
            if fn == "clip" and len(args) == 3:
                return np.clip(args[0], args[1], args[2])
            raise ConstraintSyntaxError(f"函数 `{fn}` 参数个数不合法")
        raise ConstraintSyntaxError(f"禁止的语法节点：{type(node).__name__}")

    out = _eval_vec(tree)
    if isinstance(out, np.ndarray):
        return out
    return _to_arr(out)


def evaluate_vectorized_constraints(
    constraints: Sequence[str],
    context: Mapping[str, Any],
    n: int,
) -> Any:
    """对长度 `n` 的情景批次批量校验全部硬约束，返回布尔数组 `feasible_mask`（True 表示满足全部硬约束）。"""
    import numpy as np

    mask = np.ones(n, dtype=np.bool_)
    for raw in constraints:
        expr = str(raw or "").strip()
        if not expr:
            continue
        try:
            res = evaluate_vectorized_expression(expr, context, n)
            mask = np.logical_and(mask, np.asarray(res, dtype=np.bool_))
        except (KeyError, ConstraintSyntaxError, TypeError, ValueError, OverflowError):
            return np.zeros(n, dtype=np.bool_)
    return mask
