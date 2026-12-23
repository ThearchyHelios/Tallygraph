"""Two-period identities in business units. No expression or SQL evaluation."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from math import prod

ZERO = Decimal(0)
ONE = Decimal(1)


class PlanIssue(ValueError):
    """A business-facing refusal. Never put a raw query or driver error here."""


def number(value) -> Decimal:
    try:
        result = Decimal(str(value))
        if result.is_finite() and abs(result) <= Decimal("1e300"):
            return result
    except ArithmeticError:
        pass
    raise PlanIssue("缺少有效数值，请检查两期数据和分母。")


@dataclass(frozen=True)
class Reading:
    key: str
    name: str
    unit: str
    base: Decimal
    target: Decimal

    @property
    def delta(self):
        return self.target - self.base

    @property
    def delta_unit(self):
        return "个百分点" if self.unit == "%" else self.unit

    def values(self):
        return {"metric_key": self.key, "name": self.name, "unit": self.unit,
                "base_value": float(self.base), "target_value": float(self.target),
                "delta": float(self.delta)}


def check_formula(operation: str, root, inputs) -> None:
    keys = [m.key for m in inputs]
    if operation not in ("sum", "difference", "ratio", "product"):
        raise PlanIssue("请选择受支持的计算方式。")
    if operation in ("difference", "ratio") and len(inputs) != 2:
        raise PlanIssue("相减和相除都需要按顺序选择两个指标。")
    if not 2 <= len(keys) <= 8:
        raise PlanIssue("每条公式需要 2 至 8 个构成指标。")
    if len(set(keys)) != len(keys) or root.key in keys:
        raise PlanIssue("构成指标不能重复或引用待拆解指标本身。")
    if operation in ("sum", "difference") and any(m.unit != root.unit for m in inputs):
        raise PlanIssue("相加、相减需要各构成指标与被拆解指标的单位一致。")


def closes(observed: Decimal, calculated: Decimal) -> bool:
    # Absorb floating-point dust, not an arbitrary fraction of a business total.
    return abs(observed - calculated) <= max(Decimal("1e-8"), abs(observed) * Decimal("1e-13"))


def _product_changes(before, after):
    """Shapley allocation via the integral of the multilinear product on [0, 1].

    Each factor's derivative is the product of all other factors. Polynomial
    integration avoids enumerating permutations and works for zero/negative values.
    """
    changes = []
    for i, (a, b) in enumerate(zip(before, after)):
        coefficients = [ONE]
        for j, (x, y) in enumerate(zip(before, after)):
            if j == i:
                continue
            old = coefficients
            coefficients = [ZERO] * (len(old) + 1)
            for k, c in enumerate(old):
                coefficients[k] += c * x
                coefficients[k + 1] += c * (y - x)
        changes.append((b - a) * sum(c / (k + 1) for k, c in enumerate(coefficients)))
    return changes


def formula_result(operation: str, root: Reading, inputs: list[Reading]) -> dict:
    """Check BOTH levels before attributing any part of the difference."""
    check_formula(operation, root, inputs)
    with localcontext() as ctx:
        ctx.prec = 50
        before = [m.base for m in inputs]
        after = [m.target for m in inputs]
        if operation in ("sum", "difference"):
            if operation == "difference":
                before[1], after[1] = -before[1], -after[1]
            totals = (sum(before), sum(after))
            contributions = [b - a for a, b in zip(before, after)]
            method = "按构成项增减计算"
        else:
            # Percentages are stored as 0..100 (or beyond, for attainment).
            for i, m in enumerate(inputs):
                if m.unit == "%":
                    before[i] /= 100
                    after[i] /= 100
            if operation == "ratio":
                if not before[1] or not after[1]:
                    raise PlanIssue("基期或目标期分母为零，无法核对比值。")
                before[1], after[1] = ONE / before[1], ONE / after[1]
            scale = 100 if root.unit == "%" else 1
            totals = (prod(before) * scale, prod(after) * scale)
            contributions = [x * scale for x in _product_changes(before, after)]
            method = "按各项替换顺序的平均影响计算"
        for period, observed, value in zip(("基期", "目标期"), (root.base, root.target), totals):
            if not closes(observed, value):
                raise PlanIssue(f"{period}公式结果 {value:.8g} 与「{root.name}」的读数 {observed:g} 不符，请检查口径。")
        if not closes(root.delta, sum(contributions)):
            raise PlanIssue("贡献合计与变化值不一致，请检查数值精度。")
        parts = [{**m.values(), "contribution": float(number(v)), "contribution_unit": root.delta_unit}
                 for m, v in zip(inputs, contributions)]
        return {"status": "verified", "summary": f"两期公式均成立，{method}。贡献合计 {root.delta:+g} {root.delta_unit}。",
                "details": [f"{m.name}　{m.base:g} → {m.target:g} {m.unit}，贡献 {v:+.6g} {root.delta_unit}"
                            for m, v in zip(inputs, contributions)],
                "contributions": parts, "closure_verified": True}
