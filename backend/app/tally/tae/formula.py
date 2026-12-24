"""C07 ordered formula allocations with explicit, atomic player identities."""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
from math import comb, prod

from ..contracts import AnalysisOptions, Json, digest, exact, number, require
from ..tsm.evaluation import delta_scale, evaluate
from ..tsm.model import ModelRevision
from .contributions import ZERO, account, verify_cell


def product_integral(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    """Adapted from the business branch's plan_math, here over exact rationals."""
    changes = []
    for i, (a, b) in enumerate(zip(before, after, strict=True)):
        coefficients = [Fraction(1)]
        for j, (x, y) in enumerate(zip(before, after, strict=True)):
            if i == j:
                continue
            old = coefficients
            coefficients = [ZERO] * (len(old) + 1)
            for k, c in enumerate(old):
                coefficients[k] += c * x
                coefficients[k + 1] += c * (y - x)
        changes.append((b - a) * sum(c / (k + 1) for k, c in enumerate(coefficients)))
    return changes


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


def shapley(m: ModelRevision, names: list[str], b: dict[str, Fraction], t: dict[str, Fraction],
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


def formula(m: ModelRevision, base: Json, target: Json, options: AnalysisOptions) -> Json:
    require(m.output in m.formulas, "not_formula", "当前输出没有分配公式。")
    top = m.formulas[m.output]
    underlying = options.players == "underlying"
    candidates = list(m.measures) if underlying else top.inputs
    names = list(dict.fromkeys(k for k in candidates if k in m.measures or m.formulas[k].op != "constant"))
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
    rows = [{"key": k, "label": (m.measures.get(k) or m.formulas[k]).label,
             "base": exact(b[k]), "target": exact(t[k]), "net": exact(v * scale)}
            for k, v in zip(names, allocation, strict=True)]
    error = (t[m.output] - b[m.output] - sum(allocation)) * scale
    if method == "lmdi":
        require(abs(error) <= Fraction(1, 10**50) * max(1, abs(t[m.output]), abs(b[m.output])),
                "numeric_residual", "对数平均法运算误差超出核验范围。")
    table = account(m, base, target, rows, f"formula.{method}/1", epsilon=error if method == "lmdi" else ZERO)
    return {**table, **details, "players": options.players, "positions": top.inputs, "order": m.order()}
