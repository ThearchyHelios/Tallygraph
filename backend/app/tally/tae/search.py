"""C08. Rank predicates over certified joint cells. Only disjoint identities can be summed."""
from __future__ import annotations

from fractions import Fraction
from heapq import nsmallest
from itertools import combinations
from math import comb

from ..contracts import Json, Refusal, Search, digest, exact, number, require
from ..tsm.evaluation import Model, additive, delta_scale, evaluate, measures
from ..v2_contracts import (
    CertifiedJointCell, DisplaySpec, MultiDimCandidate, MultiDimCoverage, MultiDimSearchResult,
)
from .contributions import display_indices


def _sum_indices(rows: list[Json], indices: set[int]) -> Fraction:
    return sum((number(rows[i]["net"]) for i in indices), Fraction())


def overlap(table: Json, index_sets: list[set[int]]) -> Json:
    require(1 <= len(index_sets) <= 100, "selection_size", "请选择一至一百组。")
    rows = table["rows"]
    common, union = set.intersection(*index_sets), set.union(*index_sets)
    require(union <= set(range(len(rows))), "cell_reference", "存在失效的联合格。")
    return {"union": exact(_sum_indices(rows, union)), "intersection": exact(_sum_indices(rows, common)),
            "covered": sorted(union), "common": sorted(common),
            "uncovered": exact(number(table["delta"]) - _sum_indices(rows, union)),
            "unit": table["unit"], "basis": "global"}


def _local(model: Model, rows: list[Json], cells: list[dict[tuple, Json]]) -> Json:
    # A ratio identity can cancel an intermediate denominator. The local
    # population must still satisfy every guard in the published DAG.
    values, issues = [], []
    for side in cells:
        parts = [side[key] for r in rows if (key := tuple(r["members"])) in side]
        try:
            require(all(additive(model, k) for k in measures(model)), "nonadditive_input",
                    "局部分组缺少原公式所需的可加基础量。")
            states = {k: sum((number(c["states"][k]["value"]) for c in parts), Fraction())
                      for k in measures(model)}
            values.append(evaluate(model, states)[model.output])
        except Refusal as exc:
            values.append(None)
            issues.append(exc.message)
    before, after = values
    return {"basis": "local", "base": exact(before) if before is not None else None,
            "target": exact(after) if after is not None else None,
            "delta": exact((after - before) * delta_scale(model))
            if before is not None and after is not None else None, "issues": sorted(set(issues))}


def search(model: Model, table: Json, options: Search, *, base: Json, target: Json,
           display: DisplaySpec | None = None) -> Json:
    groups, rows = table["groups"], table["rows"]
    require(len(groups) >= 2, "joint_required", "需要实际联合格，不能从两张边际表推测交集。")
    require(all(n is not None for row in rows for n in row["support"]),
            "missing_support", "联合格缺少样本量证明。")
    joint = {tuple(c["members"]) for ep in (base, target) for c in ep["cells"]}
    require("display" not in table and len(rows) == len(joint) and joint == {tuple(r["members"]) for r in rows},
            "membership_gap", "排查排名须使用完整联合格。")
    depth = min(options.depth, len(groups))
    possible = sum(comb(len(groups), k) for k in range(1, depth + 1))
    # Finish one entire projection before applying the candidate limit. Never rank a partial group.
    visited, scanned, unsupported, eligible = 0, 0, 0, []
    exhausted = False
    for size in range(1, depth + 1):
        for axes in combinations(range(len(groups)), size):
            buckets: dict[tuple, list[int]] = {}
            for i, row in enumerate(rows):
                key = tuple(row["members"][a] for a in axes)
                buckets.setdefault(key, []).append(i)
            for key, indices in sorted(buckets.items()):
                if visited >= options.max_candidates:
                    exhausted = True
                    break
                visited += 1
                subset = [rows[i] for i in indices]
                support = [sum(r["support"][side] for r in subset) for side in (0, 1)]
                if max(support) < options.support:
                    unsupported += 1
                    continue
                net = _sum_indices(rows, set(indices))
                if (options.direction == "down" and net >= 0) or (options.direction == "up" and net <= 0):
                    continue
                predicate = {groups[a]: v for a, v in zip(axes, key, strict=True)}
                eligible.append({"id": digest([groups, predicate]), "predicate": predicate,
                                 "labels": [subset[0]["labels"][a] for a in axes], "cells": indices,
                                 "support": support, "global": exact(net)})
            if exhausted:
                break
            scanned += 1
        if exhausted:
            break
    eligible.sort(key=lambda r: (-abs(number(r["global"])), len(r["predicate"]), r["id"]))
    for i, row in enumerate(eligible):
        value = abs(number(row["global"]))
        row["rank"] = (eligible[i - 1]["rank"] if i and abs(number(eligible[i - 1]["global"])) == value else i + 1)
    # D limits ranked candidates, never the input cells of a marginal. A filter
    # may hide an entire marginal but must never shrink its certified value.
    visible = eligible
    if display:
        allowed = display_indices(groups, rows, display)
        visible = [r for r in eligible if allowed.issuperset(r["cells"])]
    output = visible[:min(options.limit, display.limit) if display and display.limit else options.limit]
    cells = [{tuple(c["members"]): c for c in point["cells"]} for point in (base, target)]
    for row in output:
        row["local"] = _local(model, [rows[j] for j in row["cells"]], cells)
    ties = sum(abs(number(r["global"])) == abs(number(output[-1]["global"]))
               for r in visible[len(output):]) if output else 0
    result = {"method": "joint.absolute/1", "options": options.wire(), "unit": table["unit"],
            "groups": groups, "candidates": output, "total_axes": possible, "scanned_axes": scanned,
            "visited": visited, "unsupported": unsupported, "eligible": len(eligible), "cutoff_ties": ties,
            "complete": not exhausted, "ranking": "absolute_global", "additive": False,
            "coverage": overlap(table, [set(r["cells"]) for r in output]) if output else None}
    if display:
        result.update(display=display.wire(), search_scope="global")
        if not display.include_hidden_summary:
            for key in ("eligible", "visited", "unsupported", "cutoff_ties"):
                result.pop(key)
            if result["coverage"]:
                result["coverage"].pop("uncovered")
    return result


def _certified_cells(table, base, target):
    groups, rows = table["groups"], table["rows"]
    require("display" not in table and table.get("scope", "global") == "global"
            and table.get("check", "verified") == "verified",
            "membership_gap", "排查只能使用未经展示筛选的全量贡献表。")
    sides = []
    for endpoint in base, target:
        cells = {tuple(c["members"]): c for c in endpoint["cells"]}
        require(len(cells) == len(endpoint["cells"]) and endpoint.get("groups", groups) == groups,
                "different_grain", "排查端点的分组或成员身份不一致。")
        sides.append(cells)
    joint = sides[0].keys() | sides[1].keys()
    require(len(rows) == len(joint) and {tuple(r["members"]) for r in rows} == joint,
            "membership_gap", "联合格与两端完整成员集合不一致。")
    certified = []
    for row in rows:
        key = tuple(row["members"])
        require(len(key) == len(groups) and len(row.get("labels", key)) == len(groups),
                "different_grain", "联合格成员粒度不一致。")
        support = row.get("support")
        require(isinstance(support, list) and len(support) == 2 and all(type(s) is int and s >= 0 for s in support),
                "missing_support", "联合格缺少样本量证明。")
        for side, cells in enumerate(sides):
            expected = cells[key].get("support") if key in cells else 0
            require(expected is None or expected == support[side], "missing_support", "联合格支持度与端点不一致。")
        certified.append(CertifiedJointCell(members=list(key), support=support, net=exact(number(row["net"]))))
    return certified


def search_v3(model: Model, table: Json, options: Search, *, base: Json, target: Json,
              display: DisplaySpec | None = None, cancellation_budget: int = 1) -> MultiDimSearchResult:
    """Project only certified cells. Prioritize offsetting marginals and their opposing children.

    Projection bounds are computed before spending a candidate visit. Only a
    whole bucket can be scored. No threshold on its signed sum prunes children.
    """
    groups, rows, unit = table["groups"], table["rows"], table["unit"]
    require(2 <= len(groups) <= 16 and len(set(groups)) == len(groups) and options.depth >= 2,
            "joint_required", "联合搜索至少需要两个不同维度和两层搜索深度。")
    require(type(cancellation_budget) is int and cancellation_budget >= 0,
            "search_budget", "抵消探索预算须为非负整数。")
    depth = min(options.depth, len(groups))
    require(sum(comb(len(groups), size) for size in range(1, depth + 1)) <= 512,
            "search_budget", "轴组合超过可逐项披露的上限，请缩小联合维度或深度。")
    projections = [axes for size in range(1, depth + 1) for axes in combinations(range(len(groups)), size)]
    cells = _certified_cells(table, base, target)
    nets = [number(c.net) for c in cells]
    delta = sum(nets, Fraction())
    require(all(number(table[k]) == delta for k in ("total", "delta") if k in table),
            "not_conserved", "联合格未能还原全量贡献差额。")
    if "partition" in base and "partition" in target:
        require(table.get("partition") == [base["partition"], target["partition"]]
                and table.get("parents") == [digest(base["parent"]), digest(target["parent"])],
                "membership_gap", "联合格证明与两端完整分区不一致。")
        coordinates = [{tuple(c["members"]): digest(c) for c in ep["cells"]} for ep in (base, target)]
        require(all(row.get("coordinates") == [side.get(tuple(row["members"])) for side in coordinates]
                    for row in rows), "membership_gap", "联合格与原始分区单元不一致。")
    if "parent" in base and "parent" in target:
        require(delta == (number(target["parent"]["value"]) - number(base["parent"]["value"])) * delta_scale(model),
                "not_conserved", "联合格未能还原端点差额。")

    def buckets(axes, indices):
        by_key = {}
        for i in indices:
            key = tuple(cells[i].members[a] for a in axes)
            by_key.setdefault(key, []).append(i)
        return by_key

    def score(indices):
        net = sum((nets[i] for i in indices), Fraction())
        bound = sum((abs(nets[i]) for i in indices), Fraction())
        support = [sum(cells[i].support[j] for i in indices) for j in (0, 1)]
        return net, bound, support

    def marginals():
        for axis in range(len(groups)):
            for key, indices in buckets((axis,), range(len(cells))).items():
                net, bound, support = score(indices)
                lost = bound - abs(net)
                if lost > 0 and max(support) >= options.support:
                    yield (-lost, -lost / bound, (axis,), key, indices)

    # A bounded priority queue prevents many large, one-directional marginals
    # from consuming every visit before any interaction is examined.
    quota = min(cancellation_budget, options.limit, options.max_candidates)
    reserved, refinements = {}, {}
    for _, _, axes, key, indices in nsmallest(quota, marginals()):
        reserved[axes, key] = len(reserved)
        # Pick the second dimension that reveals most opposite movement.
        best, pair = Fraction(), []
        for axis in range(len(groups)):
            if axis in axes:
                continue
            child_axes = tuple(sorted((*axes, axis)))
            parts = []
            for child_key, subset in buckets(child_axes, indices).items():
                net, _, support = score(subset)
                if max(support) >= options.support:
                    parts.append((net, child_key))
            if not parts:
                continue
            low, high = min(parts), max(parts)
            if min(-low[0], high[0]) > best:
                best = min(-low[0], high[0])
                pair = [(child_axes, low[1]), (child_axes, high[1])]
        for child in pair:
            if len(refinements) < options.max_candidates - quota:
                refinements.setdefault(child, len(refinements))

    # Visit levels in order. At each level, reserve visits before assigning
    # the balance in descending safe-bound order. Partial axes stay searched.
    visited = unsupported = 0
    searched, unvisited, eligible = [], [], []
    complete = True
    pending = set(reserved) | set(refinements)
    for axes in projections:
        axis_names = [groups[i] for i in axes]
        if visited == options.max_candidates:
            unvisited.append(axis_names)
            complete = False
            continue
        projection = buckets(axes, range(len(cells)))
        priority = [key for a, key in pending if a == axes]
        priority.sort(key=lambda k: (reserved if len(axes) == 1 else refinements)[axes, k])
        for key in priority:
            pending.remove((axes, key))
        slots = options.max_candidates - visited - len(priority) - len(pending)
        ordinary = projection.keys() - set(priority)
        if len(ordinary) > slots:
            complete = False
            ordinary = nsmallest(slots, ordinary, key=lambda k: (-sum(abs(nets[i]) for i in projection[k]), k))
        keys = priority + sorted(ordinary)
        if projection and not keys:
            unvisited.append(axis_names)
            continue
        searched.append(axis_names)
        for key in keys:
            indices = projection[key]
            net, bound, support = score(indices)
            visited += 1
            if max(support) < options.support:
                unsupported += 1
                continue
            if (options.direction == "down" and net >= 0) or (options.direction == "up" and net <= 0):
                continue
            predicate = dict(zip(axis_names, key, strict=True))
            labels = rows[indices[0]].get("labels", cells[indices[0]].members)
            eligible.append((abs(net), axes, key, MultiDimCandidate(
                candidate_id=digest([groups, predicate]), predicate=predicate, labels=[labels[i] for i in axes],
                cells=indices, support=support, global_net=exact(net), abs_upper_bound=exact(bound),
                cancellation_ratio=exact((bound - abs(net)) / bound if bound else Fraction()), rank=1,
                reserved_for_cancellation=(axes, key) in reserved,
            )))
    eligible.sort(key=lambda item: (-item[0], len(item[1]), item[3].candidate_id))
    for i, (movement, _, _, candidate) in enumerate(eligible):
        candidate.rank = eligible[i-1][3].rank if i and movement == eligible[i-1][0] else i + 1

    # D acts only on already scored, whole predicates. Hidden cells can never
    # change a marginal, its rank, its support or the search disclosure.
    allowed = display_indices(groups, rows, display) if display else None
    visible = [(v, a, k, c) for v, a, k, c in eligible if allowed is None or allowed.issuperset(c.cells)]
    limit = min(options.limit, display.limit) if display and display.limit else options.limit
    visible.sort(key=lambda e: (0 if e[3].reserved_for_cancellation else
                                1 if (e[1], e[2]) in refinements else 2))
    output = [e[3] for e in visible[:limit]]
    ties = sum(e[0] == visible[limit-1][0] for e in visible[limit:]) if len(visible) > limit else 0
    output.sort(key=lambda c: (c.rank, len(c.predicate), c.candidate_id))
    coverage = None
    if output:
        covered = sorted({i for c in output for i in c.cells})
        union = sum((nets[i] for i in covered), Fraction())
        coverage = MultiDimCoverage(covered=covered, union=exact(union), uncovered=exact(delta - union), unit=unit)
    scope = f"已遍历指定的 {depth} 层联合格" if complete else "仅在已检查范围内排名，尚有未访问的组合或成员"
    return MultiDimSearchResult(
        groups=groups, unit=unit, certified_cells=cells, total_cells=len(cells), candidates=output,
        searched_axes=searched, unvisited_axes=unvisited, marginal_cancellation_reserved=len(reserved),
        visited=visited, unsupported=unsupported, eligible=len(eligible), cutoff_ties=ties, complete=complete,
        scope_disclosure=scope + "。切片可能重叠，覆盖按并集计算，排名不表示因果。", coverage=coverage,
    )


def selection(view: Json, ids: list[str], table: Json) -> Json:
    require("display" not in table, "cell_reference", "联合格索引须对应未裁剪的原始分区。")
    wanted = set(ids)
    selected = [set(c["cells"]) for c in view["candidates"] if c["id"] in wanted]
    require(len(selected) == len(ids) == len(wanted), "unknown_selection", "候选项重复或不属于本次排查。")
    result = overlap(table, selected)
    if not view.get("display", {}).get("include_hidden_summary", True):
        result.pop("uncovered")
    return result
