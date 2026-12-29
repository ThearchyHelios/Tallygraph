"""C08. Rank predicates over certified joint cells. Only disjoint identities can be summed."""
from __future__ import annotations

from fractions import Fraction
from itertools import combinations
from math import comb

from ..contracts import Json, Refusal, Search, digest, exact, number, require
from ..tsm.evaluation import Model, additive, delta_scale, evaluate, measures
from ..v2_contracts import DisplaySpec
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


def selection(view: Json, ids: list[str], table: Json) -> Json:
    require("display" not in table, "cell_reference", "联合格索引须对应未裁剪的原始分区。")
    wanted = set(ids)
    selected = [set(c["cells"]) for c in view["candidates"] if c["id"] in wanted]
    require(len(selected) == len(ids) == len(wanted), "unknown_selection", "候选项重复或不属于本次排查。")
    result = overlap(table, selected)
    if not view.get("display", {}).get("include_hidden_summary", True):
        result.pop("uncovered")
    return result
