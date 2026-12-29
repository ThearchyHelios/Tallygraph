"""C07 ordered formula allocations with explicit, atomic player identities."""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
from math import comb, prod

from ..contracts import AnalysisOptions, Json, digest, exact, number, require
from ..tsm.evaluation import Model, delta_scale, evaluate, measures, order
from ..v2_contracts import DefinitionGraph
from .contributions import ZERO, account, apply_display_mask, paired_cells, value, verify_cell


def _product_weights(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    """Integrate the other factors even when this factor's member changes net to zero."""
    weights = []
    for i in range(len(before)):
        coefficients = [Fraction(1)]
        for j, (x, y) in enumerate(zip(before, after, strict=True)):
            if i == j:
                continue
            old = coefficients
            coefficients = [ZERO] * (len(old) + 1)
            for k, c in enumerate(old):
                coefficients[k] += c * x
                coefficients[k + 1] += c * (y - x)
        weights.append(sum(c / (k + 1) for k, c in enumerate(coefficients)))
    return weights


def product_integral(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    """Adapted from the business branch's plan_math, here over exact rationals."""
    return [(b-a) * weight for a, b, weight in zip(before, after, _product_weights(before, after), strict=True)]


def lmdi(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    require(min(*before, *after) > 0, "lmdi_domain", "对数平均法要求所有因子在两端均严格为正。")
    x, y = prod(before), prod(after)
    with localcontext() as ctx:
        ctx.prec = 65

        def dec(v: Fraction) -> Decimal:
            return Decimal(v.numerator) / Decimal(v.denominator)

        require(x == y or dec(y / x) != 1, "lmdi_precision", "变化超出对数平均法的计算精度。")
        common = dec(x) if x == y else dec(y - x) / dec(y / x).ln()
        return [Fraction(common * dec(t / b).ln()) for b, t in zip(before, after, strict=True)]


def shapley(m: Model, names: list[str], b: dict[str, Fraction], t: dict[str, Fraction],
            *, underlying: bool) -> tuple[list[Fraction], Json]:
    n = len(names)
    require(n <= 12 and (1 << n) * len(b) <= 160000,
            "formula_budget", "精确替换超出求值预算，请选择较少的直接因子。")
    states: list[Fraction] = []
    for mask in range(1 << n):
        replacements = {k: t[k] for i, k in enumerate(names) if mask & (1 << i)}
        # Setting a primitive once changes every position referencing it.
        if underlying:
            result = evaluate(m, {**b, **replacements})
        else:
            result = evaluate(m, b, substitute={k: replacements.get(k, b[k]) for k in names})
        states.append(result[m.output])
    require(states[0] == b[m.output] and states[-1] == t[m.output],
            "player_mismatch", "替换集合无法还原原始端点。")
    contributions = []
    for i in range(n):
        bit = 1 << i
        c = sum((states[s | bit] - value) / (n * comb(n - 1, s.bit_count()))
                for s, value in enumerate(states) if not s & bit)
        contributions.append(c)
    return contributions, {"evaluations": len(states), "states_hash": digest([exact(v) for v in states])}


def formula(m: Model, base: Json, target: Json, options: AnalysisOptions) -> Json:
    require(m.output in m.formulas, "not_formula", "当前输出没有分配公式。")
    top = m.formulas[m.output]
    underlying = options.players == "underlying"
    primitives = measures(m)
    candidates = list(primitives) if underlying else top.inputs
    names = list(dict.fromkeys(k for k in candidates if k in primitives or m.formulas[k].op != "constant"))
    require(names, "no_players", "没有可替换的输入。")
    sides = []
    for endpoint in base, target:
        verify_cell(m, endpoint["parent"])
        sides.append({k: number(v) for k, v in endpoint["parent"]["formula"].items()})
    b, t = sides
    before, after = ([side[k] for k in names] for side in sides)
    multi = (top.op == "multiply" and len(set(top.inputs)) == len(top.inputs)
             and set(top.inputs) == set(names))
    method = options.method
    if method == "auto":
        method = "integral" if multi else "shapley"
    details = {}
    if method in ("integral", "lmdi"):
        require(multi, "non_multilinear", "该方法仅适用于互相独立、每项出现一次的直接乘积。")
        require(prod(before) == b[m.output] and prod(after) == t[m.output], "product_mismatch", "乘积不能还原两端。")
        if method == "integral":
            allocation = product_integral(before, after)
            if len(names) <= 8:
                check, details = shapley(m, names, b, t, underlying=underlying)
                require(check == allocation, "product_check", "多项式积分与逐项替换结果不一致。")
        else:
            allocation = lmdi(before, after)
            details = {"precision": "decimal65"}
    else:
        allocation, details = shapley(m, names, b, t, underlying=underlying)
    scale = delta_scale(m)
    rows = [{"key": k, "label": (primitives.get(k) or m.formulas[k]).label,
             "base": exact(b[k]), "target": exact(t[k]), "net": exact(v * scale)}
            for k, v in zip(names, allocation, strict=True)]
    error = (t[m.output] - b[m.output] - sum(allocation)) * scale
    if method == "lmdi":
        require(abs(error) <= Fraction(1, 10**50) * max(1, abs(t[m.output]), abs(b[m.output])),
                "numeric_residual", "对数平均法运算误差超出核验范围。")
    table = account(m, base, target, rows, f"formula.{method}/1", epsilon=error if method == "lmdi" else ZERO)
    return {**table, **details, "players": options.players, "positions": top.inputs, "order": order(m)}


def member_drilldown(m: DefinitionGraph, base: Json, target: Json, options: AnalysisOptions) -> Json:
    """An independent member view of C07, never a sum of member ratios.

    At each arithmetic node, apply the direct marginal weights of the two
    *parents* to each member's signed input changes. Linearity in those changes
    proves conservation through shared DAG nodes and preserves cancelling moves.
    The parent player table retains its own requested method and identities.
    """
    b, t = ({k: number(v) for k, v in ep["parent"]["formula"].items()} for ep in (base, target))
    steps = []
    for key in m.topological_order():
        if key in m.operands:
            continue
        node = m.formulas[key]
        inputs = node.inputs
        if node.op == "multiply":
            weights = _product_weights([b[k] for k in inputs], [t[k] for k in inputs])
        elif node.op == "divide":
            # Exact two-player Shapley weights for n/d, including zero net change of n or d.
            n, d = inputs
            weights = [(1 / b[d] + 1 / t[d]) / 2, -(b[n] + t[n]) / (2 * b[d] * t[d])]
        elif node.op == "subtract":
            weights = [1, -1]
        else:
            require(node.op in ("add", "constant"), "method_ineligible", "引用指标缺少可加分区。")
            weights = [1] * len(inputs)
        terms = list(zip(inputs, weights, strict=True))
        require(sum((w * (t[k] - b[k]) for k, w in terms), ZERO) == t[key] - b[key],
                "not_conserved", "分组贡献未能还原公式节点。")
        steps.append((key, terms))
    rows = []
    for left, right, row in paired_cells(m, base, target, tuple(m.operands)):
        changes = {k: (value(right, k) if right else ZERO) - (value(left, k) if left else ZERO)
                   for k in m.operands}
        for key, terms in steps:
            changes[key] = sum((w * changes[k] for k, w in terms), ZERO)
            exact(changes[key])
        rows.append({**row, "base": left["value"] if left else None, "target": right["value"] if right else None,
                     "net": exact(changes[m.output] * delta_scale(m))})
    table = account(m, base, target, rows, "formula.direct_by_member/1")
    table.update(groups=base["groups"], scope="global", partition=[base["partition"], target["partition"]])
    return apply_display_mask(table, options.display) if options.display else table
