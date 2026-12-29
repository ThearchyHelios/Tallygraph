"""C05 / C06. Check both parents, not just the net difference."""
from __future__ import annotations

from fractions import Fraction

from app.analysis.decompose import ratio_effects

from ..contracts import Json, digest, exact, number, require
from ..tsm.evaluation import Model, additive, delta_scale, delta_unit, dimensions, evaluate, linear_nodes, measures, ratio_of
from ..tsm.metrics import references
from ..v2_contracts import DefinitionGraph, DisplaySpec, ExecutionResultV2, MetricDagBundle
from .requirements import execution_endpoint, same_execution_domain

ZERO = Fraction()


def value(cell: Json, key: str) -> Fraction:
    if key in cell["states"]:
        return number(cell["states"][key]["value"])
    require(key in cell["formula"], "missing_measure", "缺少可核对的计算节点。")
    return number(cell["formula"][key])


def verify_cell(model: Model, cell: Json, *, bundle: MetricDagBundle | None = None) -> None:
    primitives = set(measures(model)) | {k for k, node in model.formulas.items() if node.op == "metric_ref"}
    require(primitives == cell["states"].keys(), "missing_measure", "基础量集合与计算图不符。")
    zeros = frozenset(k for k in primitives if bundle and cell["states"][k].get("certified_zero"))
    calculated = evaluate(model, {k: value(cell, k) for k in primitives}, certified_zeros=zeros)
    require(calculated[model.output] == number(cell["value"]) and
            all(exact(v) == cell["formula"].get(k) for k, v in calculated.items()),
            "endpoint_mismatch", "构成不能还原当期原值或中间节点。")


def validate_partition(m: Model, ep: Json, needed: tuple[str, ...], *,
                       bundle: MetricDagBundle | None = None) -> dict[tuple, Json]:
    if bundle:
        from .axes import discover_axes
        roles = {axis.term_id for axis in discover_axes(m, bundle=bundle).common_axes}
        require(ep.get("partition", {}).get("dependency_digest") == bundle.dependency_digest,
                "membership_gap", "分区与指标依赖不一致。")
    else:
        roles = dimensions(m)
    require(ep["groups"] and ep["cells"] and set(ep["groups"]) <= roles, "no_partition",
            "缺少可追溯的联合分区。")
    parent = ep["parent"]
    verify_cell(m, parent, bundle=bundle)
    if isinstance(m, DefinitionGraph):
        proof = ep.get("partition", {})
        counts = proof.get("parent_support")
        material = {k: v for k, v in proof.items() if k != "verified_cells"}
        require(proof.get("full_partition") and isinstance(counts, dict) and counts.keys() == m.facts.keys()
                and proof.get("graph_fingerprint") == digest(m.wire())
                and proof.get("verified_cells") == digest([material, parent, ep["groups"], ep["cells"]])
                and ep.get("assurance") and proof.get("assurance") == ep["assurance"]
                and ep["coverage"]["execution"]["complete"], "membership_gap", "执行缺少全量分区或完整性证明。")
    else:
        require(set(ep["partition"]) == set(m.facts), "no_partition", "缺少可追溯的联合分区。")
        require(all(m.dimensions[g].membership == "exclusive" for g in ep["groups"]),
                "overlapping_roles", "成员不是互斥分区。")
        for fact, proof in ep["partition"].items():
            p = parent["proofs"][fact]
            require(ep["coverage"][fact]["complete"] and proof["complete"] and proof["exclusive"]
                    and proof["members"] == p["members"] and proof["n"] == p["n"]
                    and sum(item["proofs"][fact]["n"] for item in ep["cells"]) == p["n"],
                    "membership_gap", "分组与原报计入键或期间覆盖不一致。")
    # A matched A-B delta can conceal two equal gaps. Prove every primitive
    # independently, even for a linear numerator inside a ratio.
    if bundle:
        linear = linear_nodes(m, bundle)
        require(linear.issuperset(needed), "method_ineligible", "该节点不满足可加性。")
        for key in references(m):
            require(key in linear, "nonadditive_input", "引用指标不能按成员相加。")
            require(sum((value(item, key) for item in ep["cells"]), ZERO) == value(parent, key),
                    "parent_mismatch", "分区不能还原引用指标的独立父量。")
    else:
        require(all(additive(m, k) for k in needed), "method_ineligible", "该节点不满足可加性。")
    for key, measure in measures(m).items():
        if additive(m, key):
            require(sum((value(item, key) for item in ep["cells"]), ZERO) == value(parent, key),
                    "parent_mismatch", f"分区不能还原基础量 {measure.label} 的当期父量。")
    rows = {}
    for row in ep["cells"]:
        k = tuple(row["members"])
        require(len(k) == len(ep["groups"]) and k not in rows, "duplicate_cell", "分区成员不唯一。")
        rows[k] = row
    return rows


def account(model: Model, base: Json, target: Json, rows: list[Json], method: str, *,
            epsilon: Fraction = ZERO, bundle: MetricDagBundle | None = None) -> Json:
    delta = (number(target["parent"]["value"]) - number(base["parent"]["value"])) * delta_scale(model)
    nets = [number(row["net"]) for row in rows]
    positive = sum((v for v in nets if v > 0), ZERO)
    negative = sum((v for v in nets if v < 0), ZERO)
    total = positive + negative
    require(total + epsilon == delta, "not_conserved", "贡献合计与原报差额无法核对。")
    return {"method": method, "unit": delta_unit(model, bundle=bundle), "rows": rows, "delta": exact(delta),
            "positive": exact(positive), "negative": exact(negative), "offset": exact(min(positive, -negative)),
            "total": exact(total), "unassigned": "0", "model_error": "0", "numeric_error": exact(epsilon),
            "check": "verified", "parents": [digest(base["parent"]), digest(target["parent"])]}


def paired_cells(model: Model, base: Json, target: Json, keys: tuple[str, ...], *,
                 bundle: MetricDagBundle | None = None):
    """Prove both complete partitions and outer-pair the entire joint member identity."""
    require(base["groups"] == target["groups"], "different_grain", "两端使用了不同的角色粒度。")
    left, right = (validate_partition(model, e, keys, bundle=bundle) for e in (base, target))
    if isinstance(model, DefinitionGraph):
        b, t = base["partition"], target["partition"]
        require(b.get("domain") and b["domain"] == t.get("domain")
                and (b.get("side"), t.get("side")) == ("reference", "target"),
                "different_scope", "两端分区的执行范围或方向不一致。")
    for key in sorted(set(left) | set(right)):
        b, t = left.get(key), right.get(key)
        if not (b and t):
            require(_structural_zero(model, bundle),
                    "unproved_absence", "单侧缺行，未获准将缺失成员认作真实进入或退出。")
        yield b, t, {"members": list(key), "labels": (t or b)["labels"],
                     "support": [r["support"] if r else 0 for r in (b, t)],
                     "coordinates": [digest(r) if r else None for r in (b, t)]}


def _structural_zero(model, bundle):
    graphs = [model] + ([r.definition for r in bundle.resolved_releases.values()] if bundle else [])
    return all(f.missing_group == "structural_zero" for g in graphs for f in g.facts.values())


def contributions(model: Model, base: Json | ExecutionResultV2, target: Json | ExecutionResultV2, *,
                  ratio: bool, groups: list[str] | None = None, display: DisplaySpec | None = None,
                  bundle: MetricDagBundle | None = None) -> Json:
    if isinstance(base, ExecutionResultV2) or isinstance(target, ExecutionResultV2):
        require(isinstance(model, DefinitionGraph) and isinstance(base, ExecutionResultV2)
                and isinstance(target, ExecutionResultV2), "different_scope", "两端须使用相同的执行契约。")
        same_execution_domain(base, target)
        groups = groups if groups is not None else base.replay_material["groups"]
        base = execution_endpoint(model, base, groups, side="reference")
        target = execution_endpoint(model, target, groups, side="target")
    keys = ratio_of(model, bundle=bundle) if ratio else (model.output,)
    require(keys, "no_ratio", "该指标没有获准的比率表示。")
    scale = delta_scale(model)
    items, segments = [], []
    for b, t, item in paired_cells(model, base, target, keys, bundle=bundle):
        if ratio:
            segment = tuple(value(row, k) if row else ZERO for row in (b, t) for k in keys)
            for row, n, d in ((b, *segment[:2]), (t, *segment[2:])):
                require(d > 0 or (d == n == 0), "invalid_exposure", "存在负分母或非零分子没有暴露。")
                if d:
                    require(row and row["value"] is not None, "invalid_group", "成员原公式的中间定义域不成立。")
                    verify_cell(model, row, bundle=bundle)
                    require(number(row["value"]) == n / d, "ratio_identity", "成员比率不能还原原公式。")
                else:
                    # Cancelling an intermediate denominator would bypass the original model.
                    require(model.formulas[model.output].op == "divide"
                            and tuple(model.formulas[model.output].inputs) == keys,
                            "undefined_intermediate", "原有序公式在零暴露成员上不成立。")
                    require(_structural_zero(model, bundle),
                            "unproved_zero", "未批准零暴露的进退处理。")
            item["amounts"] = [exact(v) for v in segment]
            segments.append(segment)
        else:
            for row in (b, t):
                if row:
                    verify_cell(model, row, bundle=bundle)
            v0, v1 = (value(row, model.output) if row else ZERO for row in (b, t))
            item.update(base=exact(v0), target=exact(v1), net=exact((v1 - v0) * scale))
        items.append(item)
    if not ratio:
        table = account(model, base, target, items, "additive/1", bundle=bundle)
    else:
        table = _ratios(model, base, target, items, segments, bundle=bundle)
    table.update(groups=base["groups"], scope="global", partition=[base["partition"], target["partition"]])
    return apply_display_mask(table, display) if display is not None else table


def _ratios(m: Model, base: Json, target: Json, items: list[Json], segments: list[tuple], *,
            bundle: MetricDagBundle | None = None) -> Json:
    n, d = ratio_of(m, bundle=bundle)
    db, dt = (value(endpoint["parent"], d) for endpoint in (base, target))
    require(db > 0 and dt > 0, "bad_parent", "父级暴露必须为正。")
    before, after, effects = ratio_effects(segments)
    require(before == number(base["parent"]["value"]) and after == number(target["parent"]["value"]),
            "ratio_parents", "两期父级分子分母与原报不符。")
    scale, mid = delta_scale(m), (before + after) / 2
    for item, (nb, b, nt, t), (w0, w1, r0, r1, mix, rate) in zip(items, segments, effects, strict=True):
        label = "continuing" if b and t else "enter" if t else "exit" if b else "no_exposure"
        entry = ZERO
        if m.policy.entry == "entry_net" and label in ("enter", "exit"):
            entry, mix = mix, ZERO
        # Recompute by normalized numerators, independent of the midpoint decomposition.
        net = nt / dt - nb / db - mid * (t / dt - b / db)
        require(net == rate + mix + entry and w0 == b / db and w1 == t / dt
                and (not b or r0 == nb / b) and (not t or r1 == nt / t)
                and rate == (w0 + w1) * (r1 - r0) / 2,
                "row_mismatch", "单项净贡献或权重不能独立还原。")
        item.update(base=exact(r0) if b else None, target=exact(r1) if t else None,
                    weights=[exact(w0), exact(w1)], membership=label,
                    rate=exact(rate * scale), mix=exact(mix * scale), entry=exact(entry * scale),
                    net=exact(net * scale))
    method = "ratio.midpoint/1" if m.policy.entry == "midpoint" else "ratio.entry_net/1"
    table = account(m, base, target, items, method, bundle=bundle)
    table.update(center=exact(mid), components=[n, d], totals={
        k: exact(sum((number(row[k]) for row in items), ZERO)) for k in ("rate", "mix", "entry")})
    return table


def display_indices(groups: list[str], rows: list[Json], display: DisplaySpec) -> set[int]:
    """Rows matching D's member filters, before the view-specific ordering and limit."""
    require(all(f.dimension in groups for f in display.filters),
            "display_dimension", "展示筛选须引用已分组的维度。")
    filters = [(groups.index(f.dimension), frozenset(f.members), f.op == "in") for f in display.filters]
    return {j for j, r in enumerate(rows)
            if all((r["members"][i] in allowed) == include for i, allowed, include in filters)}


def apply_display_mask(full_contribution_result: Json, display: DisplaySpec) -> Json:
    """Project D after accounting. Preserve global totals, evidence and parent coordinates."""
    table = full_contribution_result
    groups, rows = table["groups"], table["rows"]
    require(table.get("check") == "verified" and "display" not in table and
            sum((number(r["net"]) for r in rows), ZERO) == number(table["total"]) == number(table["delta"]),
            "not_conserved", "展示前须核对未经筛选的全量贡献和两期父量。")
    visible = [rows[i] for i in display_indices(groups, rows, display)]

    def sort_key(row):
        members = tuple(row["members"])
        if display.order_by == "member_asc":
            return members
        if display.order_by == "contribution_abs_desc":
            return -abs(number(row["net"])), members
        current = row["target"]
        sign = -1 if display.order_by == "value_desc" else 1
        return current is None, sign * number(current) if current is not None else ZERO, members

    visible = sorted(visible, key=sort_key)[:display.limit]
    visible_net = sum((number(row["net"]) for row in visible), ZERO)
    hidden_net = number(table["total"]) - visible_net
    view = {**table, "rows": visible, "display": display.wire(), "visible_net": exact(visible_net)}
    if display.include_hidden_summary:
        view.update(hidden_count=len(rows) - len(visible), hidden_net=exact(hidden_net))
    else:
        # Global component totals and paired offsets would disclose masked contributions.
        for key in ("positive", "negative", "offset", "totals", "hidden_net", "hidden_count"):
            view.pop(key, None)
    return view
