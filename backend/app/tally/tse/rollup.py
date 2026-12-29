"""C03. Merge group states within one business window, then evaluate the original graph."""
from __future__ import annotations

from datetime import date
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


def _partition_keys(graph, facts):
    keys = {key for cells in facts.values() for key in cells if key is not None}
    require(len(keys) <= graph.policy.max_groups, "too_many_groups", "超过分组上限，无法证明全量分区。")
    return sorted(keys)


def reduction_states(graph, facts, reductions):
    """Serialize the independent reductions in the same member order as full_partitions."""
    if not reductions:
        return {}
    keys = _partition_keys(graph, facts)
    # A structural zero has no source cell. align_v2 checks that such gaps
    # are permitted and only additive states or distinct can have them.
    return {oid: {"parent": cells[None],
                  "groups": [cells.get(k, {"qualified": 0, "valid": 0}) for k in keys]}
            for oid, cells in reductions.items()}


def _check_states(graph, op, state, values, supports, grouped):
    oid = op.operand_id
    require(isinstance(state, dict) and state.keys() == {"parent", "groups"}
            and isinstance(state["groups"], list) and len(state["groups"]) == len(values) - 1,
            "partition_gap", f"{oid} 的 reduction_states 与分区数量不符。")
    cells = [state["parent"], *state["groups"]]
    fields = {"qualified", "valid", "at"} if op.op == "latest" else {"qualified", "valid"}
    filtered = op.where is not None or any(layer.target_scope == oid for layer in graph.rule_layers)
    weights = []
    for cell, value, support in zip(cells, values, supports, strict=True):
        require(isinstance(cell, dict) and cell.keys() == fields,
                "partition_gap", f"{oid} 的 reduction_states 字段不符。")
        q, v = cell["qualified"], cell["valid"]
        require(type(q) is int and type(v) is int and type(support) is int and 0 <= v <= q <= support
                and (filtered or q == support) and (op.missing != "reject" or q == v)
                and (op.missing != "skip" or not q or v), "partition_gap", f"{oid} 的计入数与支持量不符。")
        weight = v if op.missing == "skip" else q
        weights.append(weight)
        if op.op == "distinct":
            require(value.denominator == 1 and int(weight > 0) <= value <= weight,
                    "partition_gap", f"{oid} 的去重基数与有效计入行数不符。")
        else:
            require(weight > 0, "partition_gap", f"{oid} 缺少有效计入行。")
        if op.op == "latest":
            at = cell["at"]
            require(isinstance(at, str) and date.fromisoformat(at).isoformat() == at,
                    "partition_gap", f"{oid} 的最新时点日期无效。")
    if grouped:
        require(all(sum(g[k] for g in state["groups"]) == state["parent"][k] for k in ("qualified", "valid")),
                "partition_gap", f"{oid} 的分组计入数与父级不守恒。")
    return weights


def verify_reductions(graph, groups, parent, supports, rows, states):
    """Reconcile the full, unmasked partition with its independently observed parent."""
    required = {oid for oid, op in graph.operands.items() if op.op not in {"sum", "count"}}
    if states is not None:
        require(isinstance(states, dict) and states.keys() == required,
                "partition_gap", "reduction_states 操作数范围不符。")
    require(groups or not rows, "partition_gap", "未分组时不得有分区。")
    for oid, op in graph.operands.items():
        total = number(parent[oid])
        parts = [number(row["operands"][oid]) for row in rows]
        weights = None
        if oid in required and states is not None:
            sizes = [supports[op.fact_id], *(row["support"][op.fact_id] for row in rows)]
            weights = _check_states(graph, op, states[oid], [total, *parts], sizes, bool(groups))
        if not groups:
            continue
        if op.op in {"sum", "count"}:
            require(sum(parts, Fraction()) == total, "partition_gap", f"{oid} 的分组汇总与父操作数不守恒。")
        elif op.op in {"min", "max"}:
            extreme = min if op.op == "min" else max
            require(parts and extreme(parts) == total, "partition_gap", f"{oid} 的分组极值与父操作数不符。")
        elif op.op == "avg":
            require(parts and min(parts) <= total <= max(parts), "partition_gap", f"{oid} 的父均值超出分组值域。")
            if weights:
                weighted = sum((v * n for v, n in zip(parts, weights[1:], strict=True)), Fraction())
                require(weighted == total * weights[0], "partition_gap", f"{oid} 的分组加权汇总与父操作数不守恒。")
        elif op.op == "latest":
            require(total in parts, "partition_gap", f"{oid} 的父操作数不属于任何分组终态。")
            if states is not None:
                dates = [s["at"] for s in states[oid]["groups"]]
                last = max(dates)
                require(states[oid]["parent"]["at"] == last
                        and all(v == total for v, at in zip(parts, dates, strict=True) if at == last),
                        "partition_gap", f"{oid} 的最新时点或终态值与父级不一致。")
        elif op.op == "distinct":
            # Cardinalities do not recover the set intersection. The bounds
            # coincide for a single nonempty group (and for an empty partition).
            require(all(v.denominator == 1 and v >= 0 for v in [total, *parts])
                    and max(parts, default=0) <= total <= sum(parts, Fraction()),
                    "partition_gap", f"{oid} 的父去重基数超出分组上下界。")


def align_v2(graph, facts, groups, raw_counts, *, reduction_states=None):
    """Outer-align only aggregate states and prove the full partition before D."""
    from .aggregate import evaluate_v2

    require(facts.keys() == graph.facts.keys() == raw_counts.keys() and all(None in b for b in facts.values()),
            "partition_gap", "跨事实对齐缺少独立聚合分支或父量。")
    keys = _partition_keys(graph, facts)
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
    parent_values, total = evaluate_v2(graph, parent, parent=True)
    rows = []
    additive = graph.is_linear_additive(graph.output)
    for key in keys:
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
    verify_reductions(graph, groups, parent, supports, rows, reduction_states)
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


def composite_additive(graph, children):
    """Only linear combinations of independently additive leaves conserve a sum of cells."""
    additive = {}
    for nid in graph.topological_order():
        if nid in graph.operands:
            op = graph.operands[nid]
            additive[nid] = op.op in {"sum", "count"} and op.merge_axes == "all"
        else:
            node = graph.formulas[nid]
            if node.metric_ref:
                additive[nid] = children[node.metric_ref.release_id]
            else:
                additive[nid] = node.op in {"add", "subtract"} and all(additive[c] for c in node.inputs)
    return additive[graph.output]


def rollup_composite(composite) -> str:
    """C03 for a full, verified composite partition. Display rows are never an input."""
    additive = {}
    for rid in composite.dag.topological_releases:
        additive[rid] = composite_additive(composite.dag.resolved_releases[rid].definition, additive)
    graph, result = composite.dag.parent_release.definition, composite.parent_result
    require(composite_additive(graph, additive), "non_additive", "复合指标包含不可加状态，不能按分组值求和。")
    require(result.full_partitions, "no_rollup", "缺少独立父量或完整分区。")
    require(result.replay_material.get("partition_complete"), "partition_gap", "复合分区未完整覆盖所有依赖分区。")
    total = sum((number(row["value"]) for row in result.full_partitions), Fraction())
    require(exact(total) == result.parent_total, "partition_gap", "分区无法还原复合指标独立父量。")
    return exact(total)


def _composite_value(graph, operands, refs, *, parent=False):
    from .aggregate import evaluate_v2

    if any(v is None for v in refs.values()):
        return None
    # Domains are enforced on the local inputs. A filtered positive SUM can
    # legitimately be zero when no detail row qualifies for that operand.
    inputs = {key: number(value) for key, value in {**operands, **refs}.items()}
    _, value = evaluate_v2(graph, inputs, parent=parent)
    return exact(value) if value is not None else None


def align_composite(graph, groups, local, children, additive):
    """Evaluate on independent totals and on the intersection of *unmasked* member tuples."""
    edges = {nid: node.metric_ref.release_id for nid, node in graph.formulas.items() if node.metric_ref}
    operands = local.parent_operands if local else {}
    refs = {nid: children[rid].parent_total for nid, rid in edges.items()}
    total = _composite_value(graph, operands, refs, parent=True)
    if not groups:
        return total, refs, [], False

    def index(result):
        cells = {tuple(row["members"]): row for row in result.full_partitions}
        require(len(cells) == len(result.full_partitions) and all(
            len(key) == len(groups) and dict(zip(groups, key, strict=True)) == row["groups"]
            for key, row in cells.items()
        ), "partition_gap", "复合指标的分区成员身份不一致。")
        return cells

    own = index(local) if local else {}
    parts = {rid: index(child) for rid, child in children.items()}
    # Structural zeros are proven within a fact-backed release by align_v2.
    # Across releases, a missing member has no child cell and cannot be synthesized.
    sets = [set(cells) for cells in parts.values()]
    if local:
        sets.append(set(own))
    keys = set.intersection(*sets)
    complete = all(keys == members for members in sets) and all(
        child.replay_material.get("partition_complete", True) for child in children.values()
    )
    require(len(keys) <= graph.policy.max_groups, "too_many_groups", "复合指标超过分组上限。")
    rows = []
    for key in sorted(keys):
        values = own[key]["operands"] if local else {}
        support = own[key]["support"].copy() if local else {}
        child_values = {}
        for rid, cells in parts.items():
            row = cells[key]
            child_values[rid] = row["value"]
            for fid, size in row["support"].items():
                # A shared grandchild appears once, even in a diamond-shaped dependency graph.
                support[fid if ":" in fid else f"{rid}:{fid}"] = size
        require(all(not n or n >= graph.policy.min_group_size for n in support.values()),
                "small_group", "复合指标存在低于展示下限的分组。")
        members = dict(zip(groups, key, strict=True))
        group_refs = {nid: child_values[rid] for nid, rid in edges.items()}
        value = _composite_value(graph, values, group_refs)
        row = {**members, **values, "groups": members, "members": list(key), "support": support,
               "operands": values, "metric_ref_values": group_refs, "value": value}
        if additive and complete and value is not None:
            row["contribution"] = value
        rows.append(row)
    if additive and complete and all(row["value"] is not None for row in rows):
        require(sum((number(row["value"]) for row in rows), Fraction()) == number(total),
                "partition_gap", "分区无法还原可加复合指标的独立父量。")
    return total, refs, rows, complete
