"""Bounded backward expansion over certified observation and attribution methods."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from ..contracts import Period, Refusal, digest, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import additive, comparable_windows, linear_nodes, ratio_of
from ..tsm.metrics import factor_dependencies, linked_player_groups, references, verified_bundle
from ..v2_contracts import (
    AnalysisGoal, AnalysisPlanV3, DefinitionGraph, MethodRejection, MethodSpec, MetricDagBundle,
    ObservationReuseRef, PlannedMethodStep,
)
from .axes import discover_axes

_LIMIT = "仅核对获准口径和范围内的观测，不推断因果。"
_ATTRIBUTION = "仅解释当前会计视角；不同视角不可相加，贡献不代表因果。"


@dataclass(frozen=True)
class _Method:
    spec: MethodSpec
    needs: tuple[str, ...] = ()
    grouped: bool = False


def _method(name, op, goals, proofs, cost, needs=(), *, grouped=False, limit=_LIMIT):
    return _Method(MethodSpec(method_id=name, operation=op, answers_goals=goals, required_proofs=proofs,
                              estimated_cost=cost, non_causal_limit=limit), needs, grouped)


_FORMULA = ["formula_decompose", "locate_drivers"]
_METHODS = (
    _method("read", "C01", ["read"], ["release", "authorization", "exact_parent"], 1),
    _method("grouped_read", "C02", ["read"], ["member_identity", "full_partition"], 0,
            ("read",), grouped=True),
    _method("rollup", "C03", ["read"], ["mergeable_states", "independent_parent"], 0,
            ("grouped_read",), grouped=True),
    _method("compare", "C04", ["compare"], ["same_scope", "comparable_windows", "assurance"], 0, ("read",)),
    _method("additive", "C05", ["locate_drivers"], ["additive", "two_parents", "partition_conservation"], 1,
            ("compare", "grouped_read"), grouped=True, limit=_ATTRIBUTION),
    _method("ratio", "C06", ["locate_drivers"], ["additive_ratio", "exposure", "partition_conservation"], 2,
            ("compare", "grouped_read"), grouped=True, limit=_ATTRIBUTION),
    _method("integral", "C07", _FORMULA, ["independent_product", "exact_endpoints", "conservation"], 1,
            ("compare",), limit=_ATTRIBUTION),
    _method("lmdi", "C07", _FORMULA, ["independent_product", "positive_factors", "bounded_residual"], 2,
            ("compare",), limit=_ATTRIBUTION),
    _method("shapley", "C07", _FORMULA, ["factor_dependencies", "legal_coalitions", "conservation"], 4,
            ("compare",), limit=_ATTRIBUTION),
    _method("linked_shapley", "C07", _FORMULA, ["linked_groups", "legal_coalitions", "conservation"], 4,
            ("compare",), limit=_ATTRIBUTION),
    _method("member_drilldown", "C07", _FORMULA, ["linear_children", "aligned_members", "conservation"], 2,
            ("formula", "grouped_read"), grouped=True, limit=_ATTRIBUTION),
    _method("joint_discovery", "C08", ["multi_dim_discover"], ["certified_joint", "absolute_bound", "union"], 4,
            ("basis",), grouped=True, limit="仅在已检查范围内定位，切片可能重叠，排名不代表因果。"),
    _method("bitemporal_restate", "C10", ["restate"], ["approved_versions", "time_pins", "crossed_inputs"], 4,
            ("read",), limit=_ATTRIBUTION),
)
_VARIANTS = ("integral", "lmdi", "shapley", "linked_shapley")


class MethodRegistry:
    """Method metadata is returned by value. Callers cannot edit another plan's registry."""

    def __init__(self):
        self.methods = {m.spec.method_id: _Method(m.spec.model_copy(deep=True), m.needs, m.grouped) for m in _METHODS}

    def list_methods(self) -> list[MethodSpec]:
        return [method.spec.model_copy(deep=True) for method in self.methods.values()]


def _instant(value):
    return value.astimezone(UTC) if value is not None else None


def _reuse(plan: AnalysisPlanV3, groups: list[str], sides: list[str], observations):
    candidates = {}
    seen = {}
    for obs in sorted(observations or (), key=lambda item: item.observation_id):
        if (obs.release_fingerprint != plan.release_fingerprint or obs.actor_domain != plan.actor_domain
                or obs.source_pins_digest != plan.source_pins_digest or obs.groups != groups or obs.side not in sides
                or obs.period != (plan.period if obs.side == "target" else plan.reference_period)
                or _instant(obs.as_of) != _instant(plan.as_of)):
            continue
        require(seen.setdefault(obs.observation_id, obs.side) == obs.side,
                "different_scope", "同一观测标识不能证明两个端点。")
        candidates.setdefault(obs.side, obs)
    return [candidates[side] for side in sides if side in candidates]


def _matches(method: _Method, names) -> bool:
    spec = method.spec
    return any(k in names for k in (spec.method_id, spec.operation, f"{spec.operation}.{spec.method_id}"))


class DefaultGoalMethodPlanner:
    def __init__(self, registry: MethodRegistry | None = None):
        self.registry = registry or MethodRegistry()

    def list_methods(self) -> list[MethodSpec]:
        return self.registry.list_methods()

    def plan_analysis(
        self, graph: DefinitionGraph, goal: AnalysisGoal, *, release_fingerprint: str, actor_domain: str,
        source_pins_digest: str, period: Period, reference_period: Period | None = None,
        as_of: datetime | None = None, existing_observations: list[ObservationReuseRef] | None = None,
        disabled: tuple[str, ...] = (), bundle: MetricDagBundle | None = None,
        players: Literal["direct", "underlying"] = "direct",
    ) -> AnalysisPlanV3:
        if bundle:
            bundle = verified_bundle(graph, bundle)
            require(bundle.parent_release.fingerprint == release_fingerprint,
                    "release_mismatch", "规划发布指纹与依赖图不一致。")
        # Validate coordinates before matching any observation, including
        # reference presence, timezone and the exact ordered grouping vector.
        plan = AnalysisPlanV3(plan_id="0" * 64, goal=goal, release_fingerprint=release_fingerprint,
                              actor_domain=actor_domain, source_pins_digest=source_pins_digest, period=period,
                              reference_period=reference_period, as_of=as_of)
        methods = self.registry.methods
        axes = discover_axes(graph, bundle=bundle)
        authorized = [axis.term_id for axis in axes.common_axes]
        groups = list(goal.groups)
        if not groups and goal.allow_auto_axis and goal.goal in ("locate_drivers", "multi_dim_discover"):
            groups = authorized[:2 if goal.goal == "multi_dim_discover" else 1]
        # Retain the disqualified grouping as a rejected branch, but never
        # schedule it (or reuse an observation at that grain) on a C01 read.
        grouped = bool(groups)
        if not set(groups) <= set(authorized) or _matches(methods["grouped_read"], disabled):
            groups = []
        sides = ["target", "reference"] if goal.comparing else ["target"]
        reuse = _reuse(plan, groups, sides, existing_observations)
        ratio = ratio_of(graph, bundle=bundle)
        linear = additive(graph, graph.output, bundle=bundle)
        inputs = {*graph.operands, *references(graph)}
        mergeable = (linear_nodes(graph, bundle).issuperset(inputs) if bundle
                     else all(additive(graph, k) for k in inputs))
        basis = "ratio" if ratio else "additive"
        top = graph.formulas.get(graph.output)
        footprints = factor_dependencies(graph, bundle)
        underlying = players == "underlying"
        factors = sorted(footprints[graph.output]) if underlying else (
            list(dict.fromkeys(k for k in top.inputs if footprints[k])) if top else [])
        canonical_groups = linked_player_groups(graph, bundle)
        linked = [] if underlying else canonical_groups
        product = (top and top.op == "multiply" and len(factors) == len(top.inputs)
                   and set(factors) == set(top.inputs) and not linked)
        preferred = goal.preferred_methods
        variants = [k for pref in preferred for k in _VARIANTS if pref in (k, "C07." + k)]
        formula = variants[0] if variants else ("integral" if product else "shapley")
        if linked and formula == "shapley":
            formula = "linked_shapley"
        if _matches(methods[formula], disabled) and formula == "integral":
            formula = "shapley"

        # Expand prerequisite edges backward and emit them postorder once.
        # A grouped read also contains the independent parent for both sides.
        roots = ["read"]
        if goal.comparing:
            roots.append("compare")
        if grouped:
            roots.append("grouped_read")
        for pref in preferred:
            roots.extend(k for k, m in methods.items() if _matches(m, [pref]) and k not in _VARIANTS)
        if variants or "C07" in preferred:
            roots.extend([formula, *_VARIANTS, "member_drilldown"])
        roots.extend(k for k, m in methods.items() if goal.goal in m.spec.answers_goals
                     and (not m.grouped or groups or goal.goal != "read"))
        order, parents = [], {}

        def expand(name):
            if name in parents:
                return
            method = methods[name]
            parents[name] = tuple({"basis": basis, "formula": formula}.get(p, p) for p in method.needs)
            for dependency in parents[name]:
                expand(dependency)
            order.append(name)

        for root in roots:
            expand(root)

        def check(name, method):
            op = method.spec.operation
            require(not references(graph) or bundle, "unresolved_metric", "缺少已核验的跨指标发布依赖。")
            reason = restriction(graph, op, disabled, bundle=bundle)
            require(not reason and not _matches(method, disabled), "policy_disabled", reason or "该方法已暂停。")
            if method.grouped:
                require(groups and set(groups) <= set(authorized), "groups_required", "缺少完整且获准的公共维度。")
            if op in {"C04", "C05", "C06", "C07", "C08"}:
                require(goal.comparing, "comparison_required", "缺少比较端点。")
                a, b = plan.period, plan.reference_period
                require(a.start != b.start and comparable_windows(
                    graph.policy.unequal_months, {**a.wire(), "days": a.days}, {**b.wire(), "days": b.days}),
                    "calendar_mismatch", "两端业务窗不满足比较策略。")
            if op in {"C05", "C06", "C07", "C08"}:
                require(graph.policy.compare != "relative" and graph.policy.unequal_months != "daily_rate",
                        "total_only", "相对或日均变化仅支持总差。")
            if name in ("rollup", "member_drilldown"):
                require(mergeable, "nonadditive_input", "基础量或引用指标缺少可加分区。")
            if op == "C05":
                require(linear, "nonadditive_input", "输出不是线性可加量。")
            if op == "C06":
                require(ratio, "no_ratio", "缺少可加的分子和分母。")
            if op == "C07":
                require(top and factors, "not_formula", "没有可替换的公式因子。")
                if name in ("integral", "lmdi"):
                    require(product, "non_multilinear", "要求每个独立直接因子恰好出现一次的乘积。")
                if name in ("shapley", "linked_shapley"):
                    count = len(factors) - sum(len(group.member_nodes) - 1 for group in linked)
                    work = len(footprints)
                    if underlying and bundle:
                        work += sum(len(r.definition.topological_order()) for r in bundle.resolved_releases.values())
                    require(count <= 12 and (1 << count) * work <= 160000,
                            "formula_budget", "精确替换超出求值预算。")
                if name == "linked_shapley":
                    require(linked, "no_linked_group", "没有须同时替换的直接因子。")
                if name == "shapley":
                    require(not linked, "linked_players", "共享基础量的直接因子须同时替换。")
                if name in _VARIANTS and name != formula and not (
                        name == "shapley" and formula == "integral" and product):
                    raise Refusal("method_preference", "本轮已按指定方法或默认适用条件选择其他公式方法。")
            if op == "C08":
                require(len(groups) >= 2, "joint_required", "至少需要两个共同维度。")
                require(linear or ratio, "no_basis", "缺少可核对的联合格贡献口径。")
            if op == "C10":
                require(not graph.scalar_only and not references(graph) and "restate" in graph.binding.uses
                        and graph.policy.compare != "relative",
                        "not_approved", "缺少重述授权或不支持跨版比较量。")

        chosen = set()
        for name in [*order, *(k for k in methods if k not in parents)]:
            method, spec = methods[name], methods[name].spec
            try:
                require(name in parents, "goal_mismatch", "当前目标不需要该方法。")
                if plan.explored_nodes == goal.max_plan_nodes:
                    plan.unexplored_branches.append(f"{name} 超出规划节点上限")
                    continue
                plan.explored_nodes += 1
                check(name, method)
                require(chosen.issuperset(parents[name]), "missing_prerequisite", "前置方法不可用或超出预算。")
                # On a product of independent, distinct factors the two exact
                # allocations coincide. LMDI and ratio effects are different views.
                if (name == "shapley" and product and "integral" in chosen
                        and spec.estimated_cost > methods["integral"].spec.estimated_cost):
                    plan.pruned_dominated.append(name)
                    continue
                cost = spec.estimated_cost
                if name == "read":
                    cost *= len(sides) - len(reuse)
                if plan.explored_cost + cost > goal.max_query_cost:
                    plan.unexplored_branches.append(f"{name} 超出查询代价上限")
                    continue
                plan.explored_cost += cost
                chosen.add(name)
                plan.selected_steps.append(PlannedMethodStep(
                    step_id="step_" + name, method_id=name, operation=spec.operation, sides=sides, groups=groups,
                    required=name not in ("member_drilldown", "rollup") or name in preferred
                    or f"{spec.operation}.{name}" in preferred,
                    estimated_cost=cost, reused_observations=reuse if name in ("read", "grouped_read") else [],
                    required_proofs=spec.required_proofs,
                ))
            except Refusal as exc:
                plan.rejected_methods.append(MethodRejection(method_id=name, operation=spec.operation,
                                                             code=exc.code, reason=exc.message))
        plan.complete = not plan.unexplored_branches
        plan.plan_id = digest([digest(graph.wire()), bundle.dependency_digest if bundle else None, players,
                               [group.wire() for group in canonical_groups],
                               plan.model_dump(mode="json", exclude={"plan_id"})])
        return AnalysisPlanV3.model_validate(plan.wire())


plan_analysis = DefaultGoalMethodPlanner().plan_analysis
