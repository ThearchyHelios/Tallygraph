"""C03. Merge group states within one business window, then evaluate the original graph."""
from __future__ import annotations

from fractions import Fraction

from ..contracts import Json, digest, exact, number, require
from ..tsm.evaluation import evaluate
from ..tsm.model import ModelRevision


def prove(model: ModelRevision, point: Json) -> Json:
    groups, cells, parent = point["groups"], point["cells"], point["parent"]
    require(groups and cells and set(point["partition"]) == set(model.facts),
            "no_rollup", "汇总需要已保存的分组状态与计入键分区。")
    require(all(model.dimensions[g].membership == "exclusive" for g in groups),
            "overlapping_roles", "该角色未获准按互斥分区汇总。")
    keys = {tuple(c["members"]) for c in cells}
    require(len(keys) == len(cells) and all(len(k) == len(groups) for k in keys),
            "ambiguous_cells", "分组粒度或成员身份不能唯一还原。")
    for fact, proof in point["partition"].items():
        total = parent["proofs"][fact]
        require(proof["complete"] and proof["exclusive"] and point["coverage"][fact]["complete"]
                and total["members"] == proof["members"]
                and total["n"] == proof["n"] == sum(c["proofs"][fact]["n"] for c in cells),
                "partition_gap", "无法证明各分区与总体使用同一批计入键。")
    states, inputs = {}, {}
    for key, measure in model.measures.items():
        parts = [c["states"][key] for c in cells]
        original, op = parent["states"][key], measure.state
        require(all(s["operation"] == op for s in [original, *parts])
                and all(sum(s[k] for s in parts) == original[k] for k in ("support", "skipped")),
                "state_coverage", "汇总的状态、支持量或缺失量与原值不同。")
        values = [number(s["value"]) for s in parts]
        detail = {}
        if op == "distinct":
            require(all("set" in s and len(s["set"]) == number(s["value"]) == len(set(s["set"]))
                        for s in [original, *parts]), "missing_set", "只有去重数，没有可复核的成员集合。")
            union = {item for s in parts for item in s["set"]}
            require(union == set(original["set"]), "different_members", "成员并集与总体原集合不同。")
            result = Fraction(len(union))
            detail["duplicates_removed"] = int(sum(values) - result)
        elif op in {"sum", "count"}:
            result = sum(values, Fraction())
        elif op in {"min", "max"}:
            result = (min if op == "min" else max)(values)
        else:
            # No implicit time-axis or last-write tie policy on cross-member states.
            require(False, "snapshot_axis", "时点状态未获跨成员合并授权。")
        require(result == number(original["value"]), "different_parent", "合并基础状态不能还原父值。")
        states[key] = {"method": op, "value": exact(result), **detail}
        inputs[key] = result
    values = {k: exact(v) for k, v in evaluate(model, inputs).items()}
    require(values == parent["formula"] and values[model.output] == parent["value"],
            "different_output", "按合并状态重算的公式与原报不一致。")
    return {"method": "group_state_merge/1", "output": values[model.output], "states": states,
            "groups": groups, "count": len(cells), "partition": digest(point["partition"]),
            "parent": digest(parent), "window": point["window"], "basis": "same_facts_independent_reduction"}
