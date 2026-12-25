"""Read-only analysis side of the first handshake. No query or run dependencies."""
from __future__ import annotations

from ..contracts import AnalysisOptions, Json
from ..tsm.capabilities import dependencies
from ..tsm.model import ModelRevision

MATERIALS = {
    "C01": ["精确原值", "合法执行坐标"],
    "C02": ["分组结果", "成员身份"],
    "C03": ["可合并状态", "汇总方向"],
    "C04": ["两端原值", "口径和业务窗", "同一总体"],
    "C05": ["可加贡献", "两期父量", "计入键分区"],
    "C06": ["两期分子和分母", "原公式定义域", "成员覆盖"],
    "C07": ["有序公式", "原始输入", "混合求值域"],
    "C08": ["稳定联合格", "支持度", "重叠核算"],
    "C09": ["主体和窗口", "批准假设", "独立取证动作"],
    "C10": ["两套口径", "输入共同域", "交叉求值授权"],
}

# Each recipe describes a material shape. The planner has no method table.
_RECIPES = {
    "C01": ("value",),
    "C02": ("value", "cells"),
    "C03": ("states", "cells", "partition", "merge"),
    "C04": ("value", "comparison"),
    "C05": ("comparison", "actual", "states", "cells", "partition"),
    "C06": ("comparison", "actual", "states", "cells", "partition"),
    "C07": ("comparison", "actual", "states"),
    "C08": ("comparison", "actual", "states", "cells", "partition", "joint"),
    "C09": ("investigation",),
    "C10": ("version",),
}


def contribution(model):
    return "C06" if model.ratio else "C05" if model.additive(model.output) else None


def requirements(model: ModelRevision, options: AnalysisOptions, comparing: bool, *,
                 discover=False, scope=None, actual_pair=False) -> list[Json]:
    roots = {"C01", *options.operations}
    if comparing:
        roots.add("C04")
    if options.groups:
        roots.add("C02")
    requested = roots.union(options.preferred)
    required = set().union(*(dependencies(model, k) for k in roots))
    tasks = set().union(*(dependencies(model, k) for k in requested))
    basis = contribution(model)
    auto = discover and not options.groups and basis in tasks
    needs = []
    for op in sorted(tasks):
        shape = _RECIPES[op]
        grouped = "cells" in shape
        paired = "comparison" in shape
        alternatives = auto and op in ("C02", basis)
        problem = ""
        if op in ("C05", "C06") and op != basis:
            problem = "该输出没有本方法要求的可加性或比率恒等式。"
        if op == "C07" and model.output not in model.formulas:
            problem = "没有有序公式。"
        if "actual" in shape and model.policy.compare == "relative":
            problem = "相对变化只开放总量比较。"
        if op == "C09":
            problem = "调查需要选定原件并单独授权。"
        if op == "C10":
            problem = "跨版求值须另行选择原件。"
        needs.append({"operation": op, "required": op in required, "materials": MATERIALS[op],
                      "origin": "request" if op in options.operations + options.preferred else "prerequisite",
                      "proofs": list(shape), "scope": scope, "issue": problem,
                      "depends": sorted(dependencies(model, op) - {op}),
                      "access": op in ({"C01", "C04"} if comparing else {"C01"}),
                      "states": list(model.measures) if "states" in shape else [],
                      "sides": ["target", "reference"] if paired or grouped and actual_pair else ["target"],
                      "groups": options.groups if grouped else [],
                      "alternatives": sorted(model.dimensions) if alternatives else [],
                      "rank": bool(alternatives and op == basis)})
    return needs
