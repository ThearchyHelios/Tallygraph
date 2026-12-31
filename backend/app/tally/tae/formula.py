"""C07 ordered formula allocations with explicit, atomic player identities."""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
from math import comb, prod

from ..contracts import AnalysisOptions, Json, Refusal, digest, exact, number, require
from ..tsm.evaluation import Model, delta_scale, evaluate, linear_nodes, measures, order
from ..tsm.metrics import factor_dependencies, linked_player_groups as derive_groups, references, verified_bundle
from ..v2_contracts import DefinitionGraph, LinkedPlayerGroup, MetricDagBundle
from .contributions import ZERO, account, apply_display_mask, paired_cells, value, verify_cell


def _product_weights(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    """Integrate the other factors even when this factor's member changes net to zero."""
    weights = []
    for i in range(len(before)):
        coefficients = [Fraction(1)]
        for j, (x, y) in enumerate(zip(before, after, strict=True)):
            if i == j:
                continue
            old = coefficients
            coefficients = [ZERO] * (len(old) + 1)
            for k, c in enumerate(old):
                coefficients[k] += c * x
                coefficients[k + 1] += c * (y - x)
        weights.append(sum(c / (k + 1) for k, c in enumerate(coefficients)))
    return weights


def product_integral(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    """Adapted from the business branch's plan_math, here over exact rationals."""
    return [(b-a) * weight for a, b, weight in zip(before, after, _product_weights(before, after), strict=True)]


def lmdi(before: list[Fraction], after: list[Fraction]) -> list[Fraction]:
    require(min(*before, *after) > 0, "lmdi_domain", "对数平均法要求所有因子在两端均严格为正。")
    x, y = prod(before), prod(after)
    with localcontext() as ctx:
        ctx.prec = 65

        def dec(v: Fraction) -> Decimal:
            return Decimal(v.numerator) / Decimal(v.denominator)

        require(x == y or dec(y / x) != 1, "lmdi_precision", "变化超出对数平均法的计算精度。")
        common = dec(x) if x == y else dec(y - x) / dec(y / x).ln()
        return [Fraction(common * dec(t / b).ln()) for b, t in zip(before, after, strict=True)]


def _shapley(m: Model, names: list[str], b: dict[str, Fraction], t: dict[str, Fraction],
             *, underlying: bool) -> tuple[list[Fraction], Json]:
    n = len(names)
    require(n <= 12 and (1 << n) * len(b) <= 160000,
            "formula_budget", "精确替换超出求值预算，请选择较少的直接因子。")
    states: list[Fraction] = []
    for mask in range(1 << n):
        replacements = {k: t[k] for i, k in enumerate(names) if mask & (1 << i)}
        # Setting a primitive once changes every position referencing it.
        if underlying:
            result = evaluate(m, {**b, **replacements})
        else:
            result = evaluate(m, b, substitute={k: replacements.get(k, b[k]) for k in names})
        states.append(result[m.output])
    require(states[0] == b[m.output] and states[-1] == t[m.output],
            "player_mismatch", "替换集合无法还原原始端点。")
    return _allocation(n, states), {"evaluations": len(states), "states_hash": digest([exact(v) for v in states])}


def _allocation(n, states):
    contributions = []
    for i in range(n):
        bit = 1 << i
        c = sum((states[s | bit] - value) / (n * comb(n - 1, s.bit_count()))
                for s, value in enumerate(states) if not s & bit)
        contributions.append(c)
    return contributions


def formula(m: Model, base: Json, target: Json, options: AnalysisOptions, *,
            bundle: MetricDagBundle | None = None, linked_player_groups: list[LinkedPlayerGroup] | None = None) -> Json:
    if bundle is not None or linked_player_groups is not None:
        return formula_v3(m, base, target, options, bundle=bundle, linked_player_groups=linked_player_groups)
    require(m.output in m.formulas, "not_formula", "当前输出没有分配公式。")
    top = m.formulas[m.output]
    underlying = options.players == "underlying"
    primitives = measures(m)
    candidates = list(primitives) if underlying else top.inputs
    names = list(dict.fromkeys(k for k in candidates if k in primitives or m.formulas[k].op != "constant"))
    require(names, "no_players", "没有可替换的输入。")
    sides = []
    for endpoint in base, target:
        verify_cell(m, endpoint["parent"])
        sides.append({k: number(v) for k, v in endpoint["parent"]["formula"].items()})
    b, t = sides
    before, after = ([side[k] for k in names] for side in sides)
    multi = (top.op == "multiply" and len(set(top.inputs)) == len(top.inputs)
             and set(top.inputs) == set(names))
    method = options.method
    if method == "auto":
        method = "integral" if multi else "shapley"
    details = {}
    if method in ("integral", "lmdi"):
        require(multi, "non_multilinear", "该方法仅适用于互相独立、每项出现一次的直接乘积。")
        require(prod(before) == b[m.output] and prod(after) == t[m.output], "product_mismatch", "乘积不能还原两端。")
        if method == "integral":
            allocation = product_integral(before, after)
            if len(names) <= 8:
                check, details = _shapley(m, names, b, t, underlying=underlying)
                require(check == allocation, "product_check", "多项式积分与逐项替换结果不一致。")
        else:
            allocation = lmdi(before, after)
            details = {"precision": "decimal65"}
    else:
        allocation, details = _shapley(m, names, b, t, underlying=underlying)
    scale = delta_scale(m)
    rows = [{"key": k, "label": (primitives.get(k) or m.formulas[k]).label,
             "base": exact(b[k]), "target": exact(t[k]), "net": exact(v * scale)}
            for k, v in zip(names, allocation, strict=True)]
    error = (t[m.output] - b[m.output] - sum(allocation)) * scale
    if method == "lmdi":
        require(abs(error) <= Fraction(1, 10**50) * max(1, abs(t[m.output]), abs(b[m.output])),
                "numeric_residual", "对数平均法运算误差超出核验范围。")
    table = account(m, base, target, rows, f"formula.{method}/1", epsilon=error if method == "lmdi" else ZERO)
    return {**table, **details, "players": options.players, "positions": top.inputs, "order": order(m)}


def member_drilldown(m: DefinitionGraph, base: Json, target: Json, options: AnalysisOptions, *,
                     bundle: MetricDagBundle | None = None) -> Json:
    """An independent member view of C07, never a sum of member ratios.

    At each arithmetic node, apply the direct marginal weights of the two
    *parents* to each member's signed input changes. Linearity in those changes
    proves conservation through shared DAG nodes and preserves cancelling moves.
    The parent player table retains its own requested method and identities.
    """
    inputs_to_allocate = tuple(m.operands)
    if bundle:
        inputs_to_allocate += tuple(references(m))
        require(linear_nodes(m, bundle).issuperset(inputs_to_allocate),
                "nonadditive_input", "引用指标或本地基础量不满足分组可加性。")
    b, t = ({k: number(v) for k, v in ep["parent"]["formula"].items()} for ep in (base, target))
    steps = []
    for key in m.topological_order():
        if key in inputs_to_allocate:
            continue
        node = m.formulas[key]
        inputs = node.inputs
        if node.op == "multiply":
            weights = _product_weights([b[k] for k in inputs], [t[k] for k in inputs])
        elif node.op == "divide":
            # Exact two-player Shapley weights for n/d, including zero net change of n or d.
            n, d = inputs
            weights = [(1 / b[d] + 1 / t[d]) / 2, -(b[n] + t[n]) / (2 * b[d] * t[d])]
        elif node.op == "subtract":
            weights = [1, -1]
        else:
            require(node.op in ("add", "constant"), "method_ineligible", "引用指标缺少可加分区。")
            weights = [1] * len(inputs)
        terms = list(zip(inputs, weights, strict=True))
        require(sum((w * (t[k] - b[k]) for k, w in terms), ZERO) == t[key] - b[key],
                "not_conserved", "分组贡献未能还原公式节点。")
        steps.append((key, terms))
    rows = []
    for left, right, row in paired_cells(m, base, target, inputs_to_allocate, bundle=bundle):
        changes = {k: (value(right, k) if right else ZERO) - (value(left, k) if left else ZERO)
                   for k in inputs_to_allocate}
        for key, terms in steps:
            changes[key] = sum((w * changes[k] for k, w in terms), ZERO)
            exact(changes[key])
        rows.append({**row, "base": left["value"] if left else None, "target": right["value"] if right else None,
                     "net": exact(changes[m.output] * delta_scale(m))})
    table = account(m, base, target, rows, "formula.direct_by_member/1", bundle=bundle)
    table.update(groups=base["groups"], scope="global", partition=[base["partition"], target["partition"]])
    return apply_display_mask(table, options.display) if options.display else table


def _transitive_value(bundle: MetricDagBundle, values: dict[str, Fraction], certified_zeros) -> Fraction:
    """Apply a primitive intervention once, even when several child paths share a leaf."""
    totals = {}
    for rid in [*bundle.topological_releases, bundle.parent_release.release_id]:
        parent = rid == bundle.parent_release.release_id
        g = bundle.parent_release.definition if parent else bundle.resolved_releases[rid].definition
        if g.scalar_only:
            totals[rid] = values[rid]
            continue
        inputs = {k: values[k if parent else f"{rid}:{k}"] for k in g.operands}
        inputs.update({k: totals[child] for k, child in references(g).items()})
        zeros = frozenset(k for k in g.operands if (k if parent else f"{rid}:{k}") in certified_zeros)
        totals[rid] = evaluate(g, inputs, certified_zeros=zeros)[g.output]
    return totals[bundle.parent_release.release_id]


def _atomic_shapley(blocks, base, target, evaluate_mask, work):
    n = len(blocks)
    require(0 < n <= 12 and (1 << n) * work <= 160000, "formula_budget", "精确联动替换超出求值预算。")
    # Guard both endpoints before interpreting any failure as a mixed state.
    first, last = evaluate_mask(set()), evaluate_mask(set().union(*blocks))
    require((first, last) == (base, target), "player_mismatch", "替换集合无法还原原始端点。")
    states = [first]
    for mask in range(1, (1 << n) - 1):
        changed = {k for i, block in enumerate(blocks) if mask & (1 << i) for k in block}
        try:
            states.append(evaluate_mask(changed))
        except Refusal as exc:
            raise Refusal("illegal_mixed_state", "联动替换后仍有非法混合状态，仅保留已核验端点。",
                          guard=exc.code, base=exact(base), target=exact(target)) from None
    states.append(last)
    allocation = _allocation(n, states)
    require(sum(allocation, ZERO) == target - base, "not_conserved", "联动替换未还原已证差额。")
    wire = [exact(v) for v in states]
    return allocation, {"evaluations": len(states), "states_hash": digest(wire), "states": wire,
                        "replacement_groups": blocks}


def linked_shapley(m: DefinitionGraph, names: list[str], b: dict[str, Fraction], t: dict[str, Fraction], *,
                   underlying: bool = False, bundle: MetricDagBundle | None = None,
                   linked_player_groups: list[LinkedPlayerGroup] | None = None,
                   certified_zeros: frozenset[str] = frozenset()) -> tuple[list[Fraction], Json]:
    """Exact atomic replacements, with a full guard-checked coalition witness.

    Direct groups move their entire shared footprint together. Re-evaluating
    intermediates with stale primitives could otherwise manufacture a failure
    even on the all-target coalition.
    """
    require(len(names) == len(set(names)), "player_mismatch", "替换因子不得重复。")
    if bundle:
        bundle = verified_bundle(m, bundle)
    local = factor_dependencies(m, bundle)
    refs = references(m)
    require(not refs or bundle, "unresolved_metric", "缺少已核对的引用指标。")
    required = set(names) | {m.output}
    if not underlying:
        required.update(m.operands)
        required.update(refs)
    covered = set(names) if underlying else set().union(*(local.get(k, ()) for k in names))
    require(required <= b.keys() and required <= t.keys() and covered == local[m.output]
            and (underlying or set(names) <= local.keys()),
            "player_mismatch", "替换因子或端点基础量与公式不一致。")
    groups = derive_groups(m, bundle, players=names, underlying=underlying, explicit=linked_player_groups or ())
    owners = {k: group for group in groups for k in group.member_nodes}
    blocks = []
    for key in names:
        block = owners[key].member_nodes if key in owners else [key]
        if block not in blocks:
            blocks.append(block)
    # Direct replacement needs only verified child totals, whereas underlying
    # replacement replays each child in dependency order on its own primitives.
    work = len(local)
    if underlying and bundle:
        work += sum(len(r.definition.topological_order()) for r in bundle.resolved_releases.values())

    def evaluate_mask(changed):
        if underlying:
            inputs = {k: (t if k in changed else b)[k] for k in names}
            return _transitive_value(bundle, inputs, certified_zeros) if bundle else evaluate(m, inputs)[m.output]
        moved = set().union(*(local[k] for k in changed))
        inputs = {k: (t if k in moved else b)[k] for k in m.operands}
        inputs.update({k: (t if local[k] <= moved else b)[k] for k in refs})
        state = evaluate(m, inputs, certified_zeros=certified_zeros)
        require(all(state[k] == (t if k in changed else b)[k] for k in names),
                "coupled_constraint", "共享基础量的替换违反因子约束。")
        return state[m.output]

    allocation, details = _atomic_shapley(blocks, b[m.output], t[m.output], evaluate_mask, work)
    return allocation, {**details, "linked_player_groups": [group.wire() for group in groups]}


def shapley(m: Model, names: list[str], b: dict[str, Fraction], t: dict[str, Fraction], *,
            underlying: bool, bundle: MetricDagBundle | None = None,
            linked_player_groups: list[LinkedPlayerGroup] | None = None) -> tuple[list[Fraction], Json]:
    """Definition graphs always replace through the guard-checked primitive graph."""
    if not isinstance(m, DefinitionGraph):
        return _shapley(m, names, b, t, underlying=underlying)
    return linked_shapley(m, names, b, t, underlying=underlying, bundle=bundle,
                          linked_player_groups=linked_player_groups)


def formula_v3(m: DefinitionGraph, base: Json, target: Json, options: AnalysisOptions, *,
               bundle: MetricDagBundle | None = None, method: str | None = None,
               linked_player_groups: list[LinkedPlayerGroup] | None = None) -> Json:
    top = m.formulas.get(m.output)
    require(top, "not_formula", "当前输出没有分配公式。")
    require(not references(m) or bundle, "unresolved_metric", "缺少已核对的引用指标。")
    underlying = options.players == "underlying"
    dependencies = factor_dependencies(m, bundle)
    names = (sorted(dependencies[m.output]) if underlying
             else list(dict.fromkeys(k for k in top.inputs if dependencies[k])))
    require(names, "no_players", "没有可替换的输入。")
    groups = derive_groups(m, bundle, players=names, underlying=underlying, explicit=linked_player_groups or ())
    method = method or options.method
    if method == "auto":
        method = "integral" if not underlying and top.op == "multiply" and len(names) == len(top.inputs) else "shapley"
        if groups:
            method = "linked_shapley"
    require(method in ("shapley", "linked_shapley", "integral", "lmdi"),
            "method_ineligible", "未登记的公式替换方法。")
    sides = []
    for ep in base, target:
        verify_cell(m, ep["parent"], bundle=bundle)
        state = {k: number(v) for k, v in ep["parent"]["formula"].items()}
        if underlying and bundle:
            values = ep.get("primitive_values", {})
            require(set(values) == set(names), "missing_metric", "缺少引用指标的已证基础量。")
            state.update({k: number(v) for k, v in values.items()})
        sides.append(state)
    b, t = sides
    certified = frozenset(k for ep in (base, target) for k in ep.get("certified_zeros", ())) if bundle else frozenset()

    def replacements():
        return linked_shapley(m, names, b, t, underlying=underlying, bundle=bundle,
                              linked_player_groups=groups, certified_zeros=certified)

    error = ZERO
    if method in ("integral", "lmdi"):
        require(not groups and top.op == "multiply" and len(names) == len(top.inputs)
                and set(names) == set(top.inputs), "non_multilinear", "乘积要求独立的直接因子各出现一次。")
        before, after = ([side[k] for k in names] for side in sides)
        require(prod(before) == b[m.output] and prod(after) == t[m.output], "product_mismatch", "乘积不能还原两端。")
        details = {"replacement_groups": [[k] for k in names], "linked_player_groups": []}
        if method == "integral":
            allocation = product_integral(before, after)
            if len(names) <= 8:
                check, details = replacements()
                require(check == allocation, "product_check", "多项式积分与逐项替换结果不一致。")
        else:
            allocation = lmdi(before, after)
            details["precision"] = "decimal65"
            error = (t[m.output] - b[m.output] - sum(allocation)) * delta_scale(m)
            require(abs(error) <= Fraction(1, 10**50) * max(1, abs(t[m.output]), abs(b[m.output])),
                    "numeric_residual", "对数平均法运算误差超出核验范围。")
    else:
        allocation, details = replacements()
        method = "linked_shapley" if details["linked_player_groups"] else "shapley"
    owners = {k: group.group_id for group in groups for k in group.member_nodes}
    rows = []
    for block, amount in zip(details["replacement_groups"], allocation, strict=True):
        key = block[0]
        if len(block) == 1:
            node = m.operands.get(key) or m.formulas.get(key)
            row = {"key": key, "label": node.label if node else f"基础量 {len(rows) + 1}",
                   "base": exact(b[key]), "target": exact(t[key])}
        else:
            row = {"key": owners[key], "label": "联动替换", "member_nodes": block,
                   "base": {k: exact(b[k]) for k in block}, "target": {k: exact(t[k]) for k in block}}
        rows.append({**row, "net": exact(amount * delta_scale(m))})
    table = account(m, base, target, rows, f"formula.{method}/1", epsilon=error, bundle=bundle)
    return {**table, **details, "players": options.players, "positions": top.inputs, "order": order(m),
            "factor_dependencies": {k: sorted(v) for k, v in dependencies.items()}}
