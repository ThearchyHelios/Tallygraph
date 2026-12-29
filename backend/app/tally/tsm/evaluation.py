"""Same typed evaluator for observations, formula interventions and restatements."""
from __future__ import annotations

from fractions import Fraction
from math import prod
from typing import Mapping

from ..contracts import Json, Period, exact, number, require
from ..v2_contracts.tsm_ir import DefinitionGraph
from .model import ModelRevision

Model = ModelRevision | DefinitionGraph


def _month(window: Json) -> bool:
    try:
        period = Period(start=window["start"], end=window["end"])
    except (ValueError, KeyError):
        return False
    a, b = period.start, period.end
    return (period.days == window["days"] and a.day == b.day == 1
            and (b.year - a.year) * 12 + b.month - a.month == 1)


def comparable_windows(mode: str, target: Json, reference: Json) -> bool:
    return (target["days"] == reference["days"] or mode == "daily_rate"
            or mode == "calendar_month" and _month(target) and _month(reference))


def checked_unit(model: Model, *, ordered: list[str] | None = None) -> str:
    """A unit annotation can supply missing metadata but never convert a quantity."""
    scalar = model.scalar_only if isinstance(model, DefinitionGraph) else model.scalar
    if scalar:
        return model.unit
    units = {}
    for key, op in measures(model).items():
        unit = op.unit
        if isinstance(model, DefinitionGraph) and op.measure_term and op.op not in ("count", "distinct"):
            source = model.glossary.terms[op.measure_term].unit
            require(not unit or not source or unit == source, "unit_mismatch", "计量字段与操作数单位不同。")
            unit = unit or source
        units[key] = unit
    for key in ordered or order(model):
        if key in units:
            continue
        formula = model.formulas[key]
        unit = formula.unit
        if formula.op in ("add", "subtract"):
            inputs = {units[k] for k in formula.inputs}
            require(len(inputs) == 1 and (not unit or inputs == {unit}),
                    "unit_mismatch", "加减节点须保持输入单位。")
            unit = inputs.pop()
        units[key] = unit
    derived = units[model.output]
    require(not model.unit or not derived or model.unit == derived,
            "unit_mismatch", "输出单位与计算结果不符，不能隐式换算。")
    return model.unit or derived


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
    ordered = order(model)
    if isinstance(model, DefinitionGraph):
        checked_unit(model, ordered=ordered)
    for key in ordered:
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
    unit = checked_unit(model)
    return {"percentage_points": "个百分点", "relative": "%", "difference": unit}[model.policy.compare]
