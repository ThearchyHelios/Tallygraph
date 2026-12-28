"""Independent parent and partition accumulators. The parent is never repaired from a Top N."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from typing import Any

from ..contracts import Json, Refusal, digest, exact, number, require
from ..tsm.binding import Calendar
from ..tsm.evaluation import evaluate
from ..tsm.model import Measure, ModelRevision
from ..tsm.predicates import reject_float
from .calendar import locate


def reduce_state(rows: list[Json], key: str, spec: Measure, *, allow_float: bool) -> Json:
    state: Json = {"operation": spec.state, "support": len(rows), "skipped": 0, "precision": "exact"}
    if spec.state == "count":
        return {**state, "value": str(len(rows))}
    values = []
    for row in rows:
        raw = row["values"][key]
        reject_float(raw)
        if raw is None:
            require(spec.missing != "reject", "null_value", f"基础量 {spec.label} 有空值。")
            if spec.missing == "skip":
                state["skipped"] += 1
                continue
            raw = 0
        if spec.state == "distinct":
            values.append(digest([type(raw).__name__, raw]))
            continue
        v = number(raw)
        require(spec.domain == "signed" or (v >= 0 if spec.domain == "nonnegative" else v > 0),
                "value_domain", f"基础量 {spec.label} 的明细值超出适用域。")
        values.append((row["at"], v))
    require(values or not rows, "all_missing", f"基础量 {spec.label} 全部缺失。")
    if spec.state == "distinct":
        ids = sorted(set(values))
        return {**state, "set": ids, "value": str(len(ids))}
    if spec.state == "sum":
        result = sum((v for _, v in values), Fraction())
    else:
        require(values, "empty_state", f"没有可用的{spec.label}状态。")
        if spec.state == "latest":
            at = max(t for t, _ in values)
            last = {v for t, v in values if t == at}
            require(len(last) == 1, "ambiguous_latest", "相同时点有多个不同的有效状态。")
            state["at"] = at
            result = next(iter(last))
        else:
            result = (max if spec.state == "max" else min)(v for _, v in values)
    return {**state, "value": exact(result)}


def cell(model: ModelRevision, by_fact: dict[str, list[Json]], *, parent: bool) -> Json:
    states, proofs, values = {}, {}, {}
    for name, fact in model.facts.items():
        rows = by_fact[name]
        identities = sorted(row["id"] for row in rows)
        require(len(identities) == len(set(identities)), "duplicate_fact", "同一计入键在一个格内出现多次。")
        require(rows or (fact.missing_group == "structural_zero" and not parent),
                "missing_fact", f"缺少{fact.label}材料，不能推定为零。")
        proofs[name] = {"n": len(rows), "members": digest(identities), "missing": not rows}
    for key, measure in model.measures.items():
        state = reduce_state(by_fact[measure.fact], key, measure, allow_float=model.policy.allow_binary_float)
        states[key] = state
        values[key] = number(state["value"])
    result: Json = {"states": states, "proofs": proofs, "support": min(v["n"] for v in proofs.values())}
    try:
        formula = evaluate(model, values)
    except Refusal as err:
        # A structural zero has no observed rate. The TAE must still check every original guard.
        if parent or err.code != "denominator_domain":
            raise
        return {**result, "value": None, "formula": {}, "undefined": err.code}
    return {**result, "formula": {k: exact(v) for k, v in formula.items()}, "value": exact(formula[model.output])}


def partition(model: ModelRevision, rows: dict[str, list[Json]], groups: list[str], parent: Json) -> Json:
    """Align pre-aggregated fact groups by business member tuple, never by matching totals."""
    grouped = {name: defaultdict(list) for name in rows}
    label_by_key: dict[tuple[str, ...], list[str]] = {}
    for fact, records in rows.items():
        for row in records:
            key = tuple(row["members"][g] for g in groups)
            labels = [row["labels"][g] for g in groups]
            require(label_by_key.setdefault(key, labels) == labels, "role_alignment", "同一成员的跨事实映射不一致。")
            grouped[fact][key].append(row)
            require(len(label_by_key) <= model.policy.max_groups, "too_many_groups", "分组超过批准上限，未截取前几组替代。")
    cells = []
    for key in sorted(label_by_key):
        branches = {name: groups_for_fact.get(key, []) for name, groups_for_fact in grouped.items()}
        item = cell(model, branches, parent=False)
        require(all(p["missing"] or p["n"] >= model.policy.min_group_size for p in item["proofs"].values()),
                "small_group", "部分组低于获准展示的最小样本量。")
        cells.append({"members": list(key), "labels": label_by_key[key], **item})
    proofs = {}
    for fact, parts in grouped.items():
        ids = sorted(row["id"] for records in parts.values() for row in records)
        proof = parent["proofs"][fact]
        require(len(set(ids)) == len(ids) == proof["n"] and digest(ids) == proof["members"],
                "partition_gap", "分组没有完整且互斥地覆盖父级计入键。")
        proofs[fact] = {"n": len(ids), "members": digest(ids), "exclusive": True, "complete": True}
    return {"groups": groups, "cells": cells, "partition": proofs}


def aggregate(model: ModelRevision, rows: dict[str, list[Json]], window: Json, groups: list[str]) -> Json:
    coverage = {}
    for name, records in rows.items():
        spec = model.facts[name]
        # Rebuild every timestamp-to-day conversion from retained material. This
        # also runs on offline replay, without querying the source a second time.
        if any("source_clock" in r for r in records):
            calendar = Calendar(zone=window["zone"], cutoff=window["cutoff"], exceptions=window["exceptions"])
            for row in records:
                clock = row.get("source_clock")
                require(clock and clock.get("kind") in {"instant", "local_time"}, "clock_required",
                        "时间戳原件缺少归期方式。")
                day, at = locate(clock["value"], clock["kind"], calendar)
                require(day.isoformat() == row["day"] and at.isoformat() == row["at"]
                        and window["start"] <= row["day"] < window["end"],
                        "clock_drift", "无法按封存日历重建事实归期。")
        seen_days = sorted({r["day"] for r in records})
        coverage[name] = {"expected": window["days"], "seen": len(seen_days), "days": seen_days,
                          "rule": spec.coverage,
                          "complete": bool(seen_days) and (spec.coverage != "each_day" or
                                                         len(seen_days) == window["days"])}
        require(coverage[name]["complete"], "period_gap", f"{spec.label}在所选期间缺少必要业务日或有效事实。")
    parent = cell(model, rows, parent=True)
    require(parent["support"] >= model.policy.min_group_size, "small_population", "总体低于获准展示的最小样本量。")
    result = {"window": window, "coverage": coverage, "parent": parent, "groups": [],
              "cells": [], "partition": {}, "parent_origin": "independent_reduction"}
    if groups:
        try:
            result.update(partition(model, rows, groups, parent))
        except Refusal as exc:
            result["partition_issue"] = exc.wire()
    return result
