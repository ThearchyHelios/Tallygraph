"""C10. Every coordinate is supplied by a governed evaluation, never user input."""
from __future__ import annotations

from dataclasses import dataclass

from ..contracts import Json, digest, exact, number, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import Model, delta_scale, delta_unit
from ..tsm.identity import version_domain
from ..v2_contracts import DefinitionGraph, ExecutionResultV2, ReleaseWrapperV2
from .requirements import execution_parent

_AXES = {"restate": ("10", "11"), "ordered": ("00", "01", "11"),
         "symmetric": ("00", "01", "10", "11")}


@dataclass(frozen=True)
class VersionEvidence:
    """Supplied by the authorized restatement action, never by AnalysisOptions."""
    previous: ReleaseWrapperV2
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


def allocate_v2(before: ReleaseWrapperV2, after: ReleaseWrapperV2,
                cells: dict[str, ExecutionResultV2], mode: str) -> Json:
    """Verify each rule against an independent release, then each pinned input and observation."""
    require(mode in _AXES and set(cells) == set(_AXES[mode]), "version_material", "跨版求值坐标不完整。")
    versions = (before, after)
    require(all(isinstance(v, ReleaseWrapperV2) for v in versions) and before.release_id != after.release_id
            and before.fingerprint != after.fingerprint, "version_material", "请提供两个独立的发布身份和指纹。")
    require(all(not g.scalar_only and "restate" in g.binding.uses and not restriction(g, "C10")
                for g in (before.definition, after.definition)), "not_approved", "两套口径均须具备跨版求值授权。")
    require(version_domain(before.definition) == version_domain(after.definition),
            "no_common_domain", "两端指标、粒度、单位、日历或精度不可比。")
    inputs, observations, coordinates = {}, {}, {}
    domain = None
    for key in _AXES[mode]:
        result = cells[key]
        material = result.replay_material
        rule, side = key
        release = versions[int(rule)]
        parent = execution_parent(release.definition, result, side=("reference", "target")[int(side)],
                                  release=release, inputs=versions[int(side)].definition)
        require(material["purpose"] == "restate", "not_approved", "原件未经重述授权。")
        scope = digest([material["actor_domain"], material["scope_filters"]])
        domain = domain or scope
        source = digest([scope, material["period"], material["source_pins"], material["as_of"]])
        require(domain == scope and inputs.setdefault(side, source) == source,
                "no_common_domain", "跨版求值的输入坐标不一致。")
        # Side names and plan IDs are not inputs. Re-evaluating a fixed rule on
        # one input must reproduce every primitive, even if discrepancies cancel.
        observation = digest([parent, material["parent_support"]])
        require(observations.setdefault((material["graph_fingerprint"], source), observation) == observation,
                "inconsistent_observation", "相同规则和输入的原值或基础量不同。")
        coordinates[key] = {"value": parent["value"], "formula": parent["formula"],
                            "release_id": release.release_id, "rules": release.fingerprint,
                            "input": source, "plan_id": result.plan_id, "assurance": result.assurance.wire()}
    return allocate(after.definition, coordinates, mode)
