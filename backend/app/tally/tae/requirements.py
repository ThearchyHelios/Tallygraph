"""Read-only analysis side of the first handshake. No query or run dependencies."""
from __future__ import annotations

from ..contracts import AnalysisOptions, Json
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
GROUPED = {"C02", "C03", "C05", "C06", "C08"}


def requirements(model: ModelRevision, options: AnalysisOptions, comparing: bool) -> list[Json]:
    ops = {"C01", *options.operations}
    if comparing:
        ops.add("C04")
    if options.groups or ops.intersection(GROUPED):
        ops.add("C02")
    if {"C05", "C06", "C07", "C08"} & ops:
        ops.add("C04")
    return [
        {"operation": op, "required": op in ops, "materials": MATERIALS[op],
         "states": list(model.measures) if op in {"C03", "C05", "C06", "C07", "C08", "C10"} else [],
         "groups": options.groups if op in GROUPED else [],
         "origin": "request" if op in options.operations + options.preferred else "prerequisite"}
        for op in sorted(ops | set(options.preferred))
    ]
