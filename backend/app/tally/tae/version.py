"""C10. Every coordinate is supplied by a governed evaluation, never user input."""
from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Json, digest, exact, number, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import Model, delta_scale, delta_unit
from ..tsm.identity import version_domain
from ..v2_contracts import DefinitionGraph, ExecutionResultV2
from .requirements import execution_parent

_AXES = {"restate": ("10", "11"), "ordered": ("00", "01", "11"),
         "symmetric": ("00", "01", "10", "11")}


@dataclass(frozen=True)
class VersionEvidence:
    """Supplied by the authorized restatement action, never by AnalysisOptions."""
    previous: DefinitionGraph
    cells: dict[str, ExecutionResultV2]
    mode: str = "restate"


def allocate(model: Model, cells: Json, mode: str) -> Json:
    if isinstance(model, DefinitionGraph):
        require(not model.scalar_only and not restriction(model, "C10"),
                "not_approved", "跨版求值缺少可复核的操作数或授权。")
    require(mode in _AXES, "version_method", "未登记的跨版分配方法。")
    require(set(_AXES[mode]) <= cells.keys(), "version_material", "缺少跨版求值坐标。")
    require(model.policy.compare != "relative", "version_quantity", "跨版分配需要绝对量或百分点。")
    scale = delta_scale(model)
    v = {k: number(row["value"]) * scale for k, row in cells.items()}
    result = {"mode": mode, "unit": delta_unit(model), "cells": cells}
    if mode == "restate":
        change = v["11"] - v["10"]
        return {**result, "method": "version.restate/1", "restated": exact(change)}
    delta = v["11"] - v["00"]
    if mode == "ordered":
        inputs, rules = v["01"] - v["00"], v["11"] - v["01"]
        method = "version.ordered/1"
    else:
        require(mode == "symmetric", "version_method", "未登记的跨版分配方法。")
        inputs = ((v["01"] - v["00"]) + (v["11"] - v["10"])) / 2
        rules = ((v["10"] - v["00"]) + (v["11"] - v["01"])) / 2
        method = "version.symmetric/1"
    require(inputs + rules == delta, "version_residual", "跨版分配未能还原原报差额。")
    return {**result, "method": method, "delta": exact(delta), "inputs": exact(inputs), "rules": exact(rules)}


def allocate_v2(before: DefinitionGraph, after: DefinitionGraph,
                cells: dict[str, ExecutionResultV2], mode: str) -> Json:
    """Check the rule and input axes of independently executed cross-version coordinates."""
    require(mode in _AXES and set(cells) == set(_AXES[mode]), "version_material", "跨版求值坐标不完整。")
    require(all(not g.scalar_only and "restate" in g.binding.uses and not restriction(g, "C10")
                for g in (before, after)), "not_approved", "两套口径均须具备跨版求值授权。")
    require(version_domain(before) == version_domain(after),
            "no_common_domain", "两端指标、粒度、单位、日历或精度不可比。")
    inputs, rules, coordinates = {}, {}, {}
    domain = None
    for key in _AXES[mode]:
        result = cells[key]
        material = result.replay_material
        rule, side = key
        graph = (before, after)[int(rule)]
        parent = execution_parent(graph, result)
        release = material.get("release_fingerprint") or material.get("release_id")
        actor = material.get("actor_domain")
        require(actor and release and material.get("period") and material.get("source_pins"),
                "version_material", "跨版求值必须固定发布、授权、期间和来源。")
        scope = digest([actor, material.get("scope_filters")])
        domain = domain or scope
        source = digest([material["period"], material["source_pins"], material.get("as_of")])
        require(domain == scope and rules.setdefault(rule, release) == release
                and inputs.setdefault(side, source) == source, "no_common_domain", "跨版求值的规则或输入坐标不一致。")
        coordinates[key] = {"value": parent["value"], "formula": parent["formula"], "rules": release,
                            "input": source, "plan_id": result.plan_id, "assurance": result.assurance.wire()}
    require(len(set(rules.values())) == len(rules), "no_common_domain", "请选用不同的发布版本。")
    return allocate(after, coordinates, mode)
