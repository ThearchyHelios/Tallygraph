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


def align_v2(graph, facts, groups, raw_counts):
    """Outer-align only aggregate states and prove the full partition before D."""
    from .aggregate import evaluate_v2

    require(facts.keys() == graph.facts.keys() == raw_counts.keys() and all(None in b for b in facts.values()),
            "partition_gap", "跨事实对齐缺少独立聚合分支或父量。")
    keys = set().union(*(set(cells) for cells in facts.values())) - {None}
    require(len(keys) <= graph.policy.max_groups, "too_many_groups", "超过分组上限，无法证明全量分区。")
    parent, supports = {}, {}
    for fid, cells in facts.items():
        n, operands = cells[None]
        required = {oid for oid, op in graph.operands.items() if op.fact_id == fid}
        require(operands.keys() == required and 0 <= n <= raw_counts[fid],
                "partition_gap", "事实父量与核验范围或操作数不一致。")
        require(n >= graph.policy.min_group_size or n == 0 and raw_counts[fid] == 0,
                "small_population", "总体缺失或低于最小样本量。")
        parent.update(operands)
        supports[fid] = n
        if groups:
            partitions = [v for k, v in cells.items() if k is not None]
            require(sum(size for size, _ in partitions) == n, "partition_gap", "分区无法还原父级计入数。")
            for name, value in operands.items():
                if graph.operands[name].op in {"sum", "count"}:
                    require(sum(part[name] for _, part in partitions) == value,
                            "partition_gap", "分区操作数无法还原独立父量。")
    parent_values, total = evaluate_v2(graph, parent, parent=True)
    rows = []
    additive = graph.is_linear_additive(graph.output)
    for key in sorted(keys):
        operands, counts = {}, {}
        for fid, cells in facts.items():
            if key in cells:
                size, values = cells[key]
                require(size >= graph.policy.min_group_size, "small_group", "存在低于展示下限的分组。")
            else:
                require(graph.facts[fid].missing_group == "structural_zero" and
                        all(graph.operands[o].op in {"sum", "count", "distinct"} for o in cells[None][1]),
                        "missing_fact", "部分事实缺失，不能推定为零。")
                size, values = 0, dict.fromkeys(cells[None][1], Fraction())
            operands.update(values)
            counts[fid] = size
        values, value = evaluate_v2(graph, operands, parent=False)
        parts = {k: exact(v) for k, v in operands.items()}
        members = dict(zip(groups, key, strict=True))
        row = {**members, **parts, "groups": members, "members": list(key), "support": counts,
               "operands": parts, "value": exact(value) if value is not None else None}
        if graph.policy.ratio:
            numerator, denominator = graph.policy.ratio
            # Single-period share of the parent. Two-period C06 uses the unmasked states.
            if numerator in values:
                row["contribution"] = exact(values[numerator] / parent_values[denominator])
        elif additive:
            row["contribution"] = row["value"]
        rows.append(row)
    return exact(total), {k: exact(v) for k, v in parent.items()}, rows, supports


def display_v2(graph, rows, display):
    if not display:
        return list(rows), None
    shown = [row for row in rows if all((row["groups"][f.dimension] in f.members) == (f.op == "in")
                                        for f in display.filters)]
    if display.order_by == "contribution_abs_desc":
        require(all("contribution" in row for row in shown), "no_contribution", "无法证明可加贡献。")
        shown.sort(key=lambda r: -abs(number(r["contribution"])))
    elif display.order_by in {"value_asc", "value_desc"}:
        sign = -1 if display.order_by == "value_desc" else 1
        shown.sort(key=lambda r: (r["value"] is None, sign * number(r["value"] or 0)))
    shown = shown[:display.limit]
    visible = {tuple(r["members"]) for r in shown}
    hidden = [r for r in rows if tuple(r["members"]) not in visible]
    if not display.include_hidden_summary or not hidden:
        return shown, None
    parts = {k: exact(sum(number(r["operands"][k]) for r in hidden))
             for k, op in graph.operands.items() if op.op in {"sum", "count"}}
    summary = {"masked_members": len(hidden), "operands": parts}
    if all("contribution" in r for r in hidden):
        net = sum(number(r["contribution"]) for r in hidden)
        summary.update(value=exact(net), contribution=exact(net))
        if graph.policy.compare == "percentage_points":
            summary["contribution_pp"] = exact(100 * net)
    return shown, summary
