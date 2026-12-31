"""Same typed evaluator for observations, formula interventions and restatements."""
from __future__ import annotations

from fractions import Fraction
from math import prod
from typing import Mapping

from ..contracts import Json, Period, Refusal, exact, number, require
from ..v2_contracts.phase3_planning import MetricDagBundle
from ..v2_contracts.tsm_ir import DefinitionGraph
from .metrics import references, verified_bundle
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


def checked_unit(model: Model, *, ordered: list[str] | None = None, bundle: MetricDagBundle | None = None) -> str:
    """A unit annotation can supply missing metadata but never convert a quantity."""
    if bundle is not None:
        checked = verified_bundle(model, bundle)
        return checked.resolved_units()[checked.parent_release.release_id]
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
    if isinstance(model, DefinitionGraph) and references(model):
        # Unannotated references defer dimensional checks to MetricDagBundle.
        # In particular, a hybrid add may have just one known unit at authoring time.
        try:
            units = model.inferred_units()
        except ValueError:
            raise Refusal("unit_mismatch", "引用公式的输入单位不一致。") from None
        derived = units[model.output]
        require(not model.unit or not derived or model.unit == derived,
                "unit_mismatch", "输出单位与计算结果不符，不能隐式换算。")
        return model.unit or derived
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


def linear_nodes(graph: DefinitionGraph, bundle: MetricDagBundle) -> set[str]:
    """Propagate additivity through pinned releases once, bottom up."""
    require(bundle.parent_release.definition == graph, "release_mismatch", "依赖与父口径不一致。")
    linear = set()
    for release in [*(bundle.resolved_releases[k] for k in bundle.topological_releases), bundle.parent_release]:
        g = release.definition
        nodes = {k for k, op in g.operands.items() if op.op in ("sum", "count") and op.merge_axes == "all"}
        for k in g.topological_order():
            node = g.formulas.get(k)
            if node and ((node.metric_ref and node.metric_ref.release_id in linear)
                         or node.op in ("add", "subtract") and nodes.issuperset(node.inputs)):
                nodes.add(k)
        if g.output in nodes:
            linear.add(release.release_id)
    return nodes


def additive(model: Model, key: str, *, bundle: MetricDagBundle | None = None) -> bool:
    if bundle is not None:
        return key in linear_nodes(model, bundle)
    return model.is_linear_additive(key) if isinstance(model, DefinitionGraph) else model.additive(key)


def ratio_of(model: Model, *, bundle: MetricDagBundle | None = None) -> tuple[str, str] | None:
    if model.policy.ratio:
        return model.policy.ratio
    top = model.formulas.get(model.output)
    if top and top.op == "divide" and all(additive(model, k, bundle=bundle) for k in top.inputs):
        return top.inputs[0], top.inputs[1]
    return None


def order(model: Model) -> list[str]:
    return model.topological_order() if isinstance(model, DefinitionGraph) else model.order()


def evaluate(model: Model, values: Mapping[str, Fraction], *,
             substitute: Mapping[str, Fraction] | None = None,
             certified_zeros: frozenset[str] = frozenset()) -> dict[str, Fraction]:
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
            # A positive row domain can still yield an empty filtered sum.
            # Only a revalidated composite receipt can certify this exact zero.
            empty = (key in certified_zeros and not value and isinstance(model, DefinitionGraph)
                     and primitives[key].op in ("sum", "count", "distinct"))
            require(empty or domain == "signed" or (value >= 0 if domain == "nonnegative" else value > 0),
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


def delta_unit(model: Model, *, bundle: MetricDagBundle | None = None) -> str:
    unit = checked_unit(model, bundle=bundle)
    return {"percentage_points": "个百分点", "relative": "%", "difference": unit}[model.policy.compare]
