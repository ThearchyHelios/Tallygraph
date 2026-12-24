"""Same typed evaluator for observations, formula interventions and restatements."""
from __future__ import annotations

from fractions import Fraction
from math import prod
from typing import Mapping

from ..contracts import exact, number, require
from .model import ModelRevision


def evaluate(model: ModelRevision, values: Mapping[str, Fraction], *,
             substitute: Mapping[str, Fraction] | None = None) -> dict[str, Fraction]:
    state: dict[str, Fraction] = {}
    for key in model.order():
        if substitute and key in substitute:
            value = substitute[key]
        elif key in model.measures:
            require(key in values, "missing_measure", f"缺少基础量 {key}。")
            value = values[key]
            domain = model.measures[key].domain
            require(domain == "signed" or (value >= 0 if domain == "nonnegative" else value > 0),
                    "measure_domain", f"基础量 {key} 超出适用域。")
        else:
            node = model.formulas[key]
            terms = [state[k] for k in node.inputs]
            match node.op:
                case "constant":
                    value = number(node.value)
                case "divide":
                    legal = terms[1] > 0 if node.denominator == "positive" else terms[1] != 0
                    require(legal, "denominator_domain", f"公式 {key} 的分母不满足口径要求。")
                    value = terms[0] / terms[1]
                case "add":
                    value = sum(terms, Fraction())
                case "subtract":
                    value = terms[0] - terms[1]
                case "multiply":
                    value = prod(terms, start=Fraction(1))
                case _:
                    raise ValueError(node.op)
        exact(value)  # bound intermediate growth even if a later operation cancels it
        state[key] = value
    return state


def delta_scale(model: ModelRevision) -> int:
    return 100 if model.policy.compare == "percentage_points" else 1


def delta_unit(model: ModelRevision) -> str:
    return {"percentage_points": "个百分点", "relative": "%", "difference": model.unit}[model.policy.compare]
