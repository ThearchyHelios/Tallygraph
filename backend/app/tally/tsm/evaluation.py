"""Same typed evaluator for observations, formula interventions and restatements."""
from __future__ import annotations

from fractions import Fraction
from math import prod
from typing import Mapping

from ..contracts import exact, number, require
from ..v2_contracts.tsm_ir import DefinitionGraph
from .model import ModelRevision

Model = ModelRevision | DefinitionGraph


def measures(model: Model):
    return model.operands if isinstance(model, DefinitionGraph) else model.measures


def dimensions(model: Model) -> set[str]:
    if isinstance(model, DefinitionGraph):
        return {k for k, term in model.glossary.terms.items() if term.kind == "dimension"}
    return set(model.dimensions)


def additive(model: Model, key: str) -> bool:
    return model.is_linear_additive(key) if isinstance(model, DefinitionGraph) else model.additive(key)


def ratio_of(model: Model) -> tuple[str, str] | None:
    if model.policy.ratio:
        return model.policy.ratio
    top = model.formulas.get(model.output)
    if top and top.op == "divide" and all(additive(model, k) for k in top.inputs):
        return top.inputs[0], top.inputs[1]
    return None


def order(model: Model) -> list[str]:
    return model.topological_order() if isinstance(model, DefinitionGraph) else model.order()


def evaluate(model: Model, values: Mapping[str, Fraction], *,
             substitute: Mapping[str, Fraction] | None = None) -> dict[str, Fraction]:
    state: dict[str, Fraction] = {}
    primitives = measures(model)
    for key in order(model):
        if substitute and key in substitute:
            value = substitute[key]
        elif key in primitives:
            require(key in values, "missing_measure", f"缺少基础量 {key}。")
            value = values[key]
            domain = primitives[key].domain
            require(domain == "signed" or (value >= 0 if domain == "nonnegative" else value > 0),
                    "measure_domain", f"基础量 {key} 超出适用域。")
        else:
            node = model.formulas[key]
            terms = [state[k] for k in node.inputs]
            match node.op:
                case "constant":
                    value = number(node.constant_value if isinstance(model, DefinitionGraph) else node.value)
                case "metric_ref":
                    require(key in values, "missing_metric", "缺少已固定版本的引用指标原值。")
                    value = values[key]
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


def delta_scale(model: Model) -> int:
    return 100 if model.policy.compare == "percentage_points" else 1


def delta_unit(model: Model) -> str:
    return {"percentage_points": "个百分点", "relative": "%", "difference": model.unit}[model.policy.compare]
