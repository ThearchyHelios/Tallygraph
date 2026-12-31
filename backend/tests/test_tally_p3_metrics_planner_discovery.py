"""Phase 3 analysis from pinned graphs, verified child executions and global partitions."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from itertools import product
from types import SimpleNamespace

import pytest

from app.tally.contracts import AnalysisOptions, Period, Refusal, Search, digest, exact, number
from app.tally.tae.analysis import EDITION_V3, METHODS, analyze_v3
from app.tally.tae.axes import DefaultAxisDiscoverer, discover_axes
from app.tally.tae.contributions import contributions
from app.tally.tae.formula import formula_v3, linked_shapley, shapley
from app.tally.tae.planner import DefaultGoalMethodPlanner, MethodRegistry, plan_analysis
from app.tally.tae.requirements import execution_endpoint, execution_parent
from app.tally.tae.search import search_v3
from app.tally.tae.version import allocate, allocate_v2, restate_bitemporal
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tsm.evaluation import additive, checked_unit, evaluate, ratio_of
from app.tally.tsm.glossary import GlossaryRenderer
from app.tally.tsm.identity import executable_identity, execution_coordinates
from app.tally.tsm.metrics import DefaultMetricDagResolver, factor_dependencies, linked_player_groups, resolve_dag
from app.tally.v2_contracts import (
    AnalysisGoal, AnalysisPlanV3, AssuranceReceipt, AxisDiscoverer, BiTemporalEvidence, BusinessGlossary,
    CommonWatermarkClosure, CompositeExecutionResultV3, DefinitionGraph, DisplaySpec, EntityRelation,
    ExecutionRequestV2, ExecutionResultV2, FormulaNode, GlossaryTerm, GoalMethodPlanner, LinkedPlayerGroup,
    MetricDagBundle, MetricDagResolver, MetricDependencyPin, MetricRef, MultiDimSearchResult,
    ObservationReuseRef, PhysicalBindingV2, PredicateExpr, PredicateLeaf, ReleaseWrapperV2, local_fact_subgraph,
)
from tests.test_tally_p2_tsm_rules_tae import _aligned, _bitemporal, _multifact
from tests.test_tally_v2_phase3_contracts import _leaf_release, _pure_composite
from tests.test_tally_v2_tsm_tae import flagship, pair, request, result as _result

DAY = Period(start="2026-01-02", end="2026-01-03")
INSTANT = datetime(2026, 3, 1, tzinfo=UTC)


def _wrap(g, rid):
    g = DefinitionGraph.model_validate(g.wire())
    return ReleaseWrapperV2(definition=g, release_id=rid, fingerprint=digest(g.wire()),
                            space_id=g.space_id, version=1)


def _ref(name, release):
    return FormulaNode(node_id=name, label="固定指标", op="metric_ref", metric_ref=MetricRef(
        release_id=release.release_id, object_id=release.definition.object_id,
        version=release.version, fingerprint=release.fingerprint))


def _combine(rid, *children, op="add"):
    formulas = {f"x{i}": _ref(f"x{i}", child) for i, child in enumerate(children)}
    if len(children) > 1:
        formulas["out"] = FormulaNode(node_id="out", label="结果", op=op, inputs=list(formulas))
    return _wrap(DefinitionGraph(
        name="合计", object_id=rid, owner="owner", glossary=BusinessGlossary(), binding=PhysicalBindingV2(),
        formulas=formulas, output="out" if len(children) > 1 else "x0",
    ), rid)


def _map(*releases):
    return {r.release_id: r for r in releases}


def test_diamond_pins_identity_manifest_and_qualified_footprints():
    rev, cost = _leaf_release("rev-r1", "revenue"), _leaf_release("cost-r1", "cost")
    manifest = {"definition": rev.definition.wire(), "release_id": rev.release_id, "version": 1}
    rev.fingerprint = digest(manifest)
    profit = _combine("profit", rev, cost, op="subtract")
    parent = _combine("margin", profit, rev, op="divide")
    releases = _map(rev, cost, profit, _leaf_release("unused", "unused"))
    resolver = DefaultMetricDagResolver()
    assert isinstance(resolver, MetricDagResolver)
    with pytest.raises(Refusal):
        resolve_dag(parent, releases)
    dag = resolver.resolve_dag(parent, releases, release_manifests={rev.release_id: manifest})
    assert MetricDagBundle.model_validate(dag.wire()) == dag
    assert dag.topological_releases == ["rev-r1", "cost-r1", "profit"]
    assert resolve_dag(parent, dict(reversed(releases.items())), release_manifests=dag.release_manifests) == dag
    assert factor_dependencies(parent.definition, dag)["x0"] == {"rev-r1:m1", "cost-r1:m1"}
    assert dag.linked_player_groups[0].member_nodes == ["x0", "x1"]
    assert dag.linked_player_groups[0].shared_primitives == ["rev-r1:m1"]
    assert ratio_of(parent.definition, bundle=dag) == ("x0", "x1")
    assert additive(parent.definition, "x0", bundle=dag)
    assert executable_identity(parent.definition) == executable_identity(parent.definition, bundle=dag)
    description, _ = GlossaryRenderer().render_definition(parent.definition, bundle=dag)
    assert "固定引用" in description and "版本 1" in description and "CNY" in description
    assert all(word not in description for word in ("tbl1", "src1", "rev-r1", "cost-r1", "amt"))
    dag.resolved_releases[rev.release_id].definition.unit = "kg"
    with pytest.raises(Refusal):
        checked_unit(parent.definition, bundle=dag)


@pytest.mark.parametrize("change", ["missing", "key", "version", "object", "fingerprint", "space", "cutoff",
                                    "draft", "floor", "unit", "duplicate", "cycle", "definition"])
def test_dag_fails_closed_on_invalid_edges(change):
    a, b = _leaf_release("r", "revenue"), _leaf_release("c", "cost")
    if change == "draft":
        b = _leaf_release("c", "cost", lifecycle="draft_explore")
    elif change == "unit":
        b = _leaf_release("c", "cost", unit="kg")
    elif change == "duplicate":
        b = _leaf_release("c", "revenue")
    elif change == "space":
        b.definition.space_id = b.space_id = "other"
        b.fingerprint = digest(b.definition.wire())
    elif change == "cutoff":
        b.definition.binding.calendar.cutoff = datetime(2026, 1, 1, 6).time()
        b.fingerprint = digest(b.definition.wire())
    parent = _pure_composite(a, b, min_level="L3" if change == "floor" else "L2")
    children = _map(a, b)
    if change == "missing":
        children.pop("c")
    elif change == "key":
        b.release_id = "other"
    elif change == "version":
        b.version += 1
    elif change == "object":
        b.definition.object_id = "other"
    elif change == "fingerprint":
        b.fingerprint = "f" * 64
    elif change == "cycle":
        parent.definition.formulas["cost"].metric_ref.release_id = parent.release_id
    elif change == "definition":
        b.definition.operands["m1"].op = "max"
    with pytest.raises(Refusal):
        resolve_dag(parent, children)


def test_hybrid_deferred_unit_and_transitive_composite_units():
    rev = _leaf_release("r", "revenue")
    local = _leaf_release("h", "hybrid").definition
    local.formulas = {"ref": _ref("ref", rev),
                      "net": FormulaNode(node_id="net", label="净额", op="subtract", inputs=["ref", "m1"])}
    local.output = "net"
    parent = _wrap(local, "h")
    assert checked_unit(local) == checked_unit(local, bundle=resolve_dag(parent, _map(rev))) == "CNY"
    area = _combine("area", rev, rev, op="multiply")
    with pytest.raises(Refusal) as exc:
        resolve_dag(_combine("bad", area, rev), _map(area, rev))
    assert exc.value.code == "unit_mismatch"


def test_dag_limits_longest_path_and_distinct_release_count():
    leaf = _leaf_release("leaf", "leaf")
    releases = _map(leaf)
    node = leaf
    for i in range(16):
        node = _combine(f"depth{i}", node)
        releases[node.release_id] = node
    assert len(resolve_dag(node, releases).resolved_releases) == 16
    with pytest.raises(Refusal) as exc:
        resolve_dag(_combine("deep", leaf, node), releases)
    assert exc.value.code == "metric_depth"
    leaves = [_leaf_release(f"r{i}", f"o{i}") for i in range(30)]
    branches = [_combine(f"branch{i}", *leaves[10*i:10*i+10]) for i in range(3)]
    with pytest.raises(Refusal) as exc:
        resolve_dag(_combine("root", *branches), _map(*branches, *leaves))
    assert exc.value.code == "metric_budget"
    branches[2] = _combine("last", *leaves[20:29])
    assert len(resolve_dag(_combine("root", *branches), _map(*branches, *leaves)).resolved_releases) == 32


def _guarded():
    g = _multifact("product")
    g.policy.ratio = None
    g.policy.compare = "difference"
    g.unit = ""
    g.formulas = {
        "d": FormulaNode(node_id="d", label="差", op="subtract", inputs=["actual", "plan"]),
        "q": FormulaNode(node_id="q", label="商", op="divide", inputs=["capacity", "d"]),
        "one": FormulaNode(node_id="one", label="一", op="constant", constant_value="1"),
        "factor": FormulaNode(node_id="factor", label="因子", op="multiply", inputs=["q", "one"]),
        "result": FormulaNode(node_id="result", label="结果", op="multiply", inputs=["actual", "factor"]),
    }
    return DefinitionGraph.model_validate(g.wire())


def test_direct_illegal_mixed_state_relinks_without_zero_fill_and_underlying_fails_closed():
    g = _guarded()
    b = evaluate(g, dict(actual=Fraction(10), plan=Fraction(5), capacity=Fraction(10)))
    t = evaluate(g, dict(actual=Fraction(5), plan=Fraction(2), capacity=Fraction(6)))
    assert factor_dependencies(g)["factor"] == {"actual", "plan", "capacity"}
    assert linked_player_groups(g)[0].member_nodes == ["actual", "factor"]
    allocation, proof = shapley(g, ["actual", "factor"], b, t, underlying=False)
    assert proof["states"] == ["20", "10"] and allocation == [Fraction(-10)]
    with pytest.raises(Refusal) as exc:
        shapley(g, ["actual", "plan", "capacity"], b, t, underlying=True)
    assert exc.value.code == "illegal_mixed_state"
    assert exc.value.details == {"guard": "denominator_domain", "base": "20", "target": "10"}
    group = LinkedPlayerGroup(group_id="balance", member_nodes=["actual", "plan"], reason="共同约束")
    allocation, proof = linked_shapley(g, ["actual", "plan", "capacity"], b, t, underlying=True,
                                       linked_player_groups=[group])
    assert proof["states"] == ["20", "50/3", "12", "10"]
    assert sum(allocation) == t[g.output] - b[g.output]


def test_public_shapley_replaces_shared_ratio_players_together_even_when_mixes_are_legal():
    graph = _multifact("product")
    base = evaluate(graph, {"actual": Fraction(10), "plan": Fraction(12), "capacity": Fraction(20)})
    target = evaluate(graph, {"actual": Fraction(30), "plan": Fraction(20), "capacity": Fraction(40)})
    allocation, proof = shapley(graph, ["fill", "load"], base, target, underlying=False)
    assert allocation == [Fraction(1, 4)]
    assert proof["states"] == ["1/2", "3/4"]
    assert proof["replacement_groups"] == [["fill", "load"]]
    assert proof["linked_player_groups"][0]["shared_primitives"] == ["plan"]


@pytest.mark.parametrize("side", ["base", "target"])
def test_public_shapley_cannot_substitute_around_positive_domain_guard(side):
    graph = flagship()
    graph.operands["left"].domain = "positive"
    good = evaluate(graph, {"left": Fraction(1), "right": Fraction(2)})
    bad = {**good, "left": Fraction(-1), graph.output: Fraction(-1, 2)}
    base, target = (bad, good) if side == "base" else (good, bad)
    with pytest.raises(Refusal) as exc:
        shapley(graph, ["left", "right"], base, target, underlying=False)
    assert exc.value.code == "measure_domain"


def test_underlying_formula_preserves_explicit_atomic_constraints():
    graph = _guarded()

    def point(actual, plan, capacity):
        inputs = {"actual": Fraction(actual), "plan": Fraction(plan), "capacity": Fraction(capacity)}
        state = {key: exact(v) for key, v in evaluate(graph, inputs).items()}
        return {"parent": {"value": state[graph.output], "formula": state,
                           "states": {k: {"value": state[k]} for k in inputs}}}

    base, target = point(10, 5, 10), point(5, 2, 6)
    options = AnalysisOptions(players="underlying", method="shapley")
    with pytest.raises(Refusal) as exc:
        formula_v3(graph, base, target, options)
    assert exc.value.code == "illegal_mixed_state"
    group = LinkedPlayerGroup(group_id="balance", member_nodes=["actual", "plan"], reason="共同约束")
    view = formula_v3(graph, base, target, options, linked_player_groups=[group])
    assert view["method"] == "formula.linked_shapley/1" and view["linked_player_groups"] == [group.wire()]
    assert view["states"] == ["20", "50/3", "12", "10"]
    assert [r["key"] for r in view["rows"]] == ["balance", "capacity"]
    assert view["total"] == "-10"


def _plan(graph, goal, **kwargs):
    coordinates = dict(release_fingerprint=digest(graph.wire()), actor_domain="ledger", period=DAY,
                       reference_period=DAY.previous() if goal.comparing else None,
                       source_pins_digest=digest({"source": "fixed"}), as_of=INSTANT)
    return plan_analysis(graph, goal, **{**coordinates, **kwargs})


def test_registry_preserves_distinct_perspectives_and_prunes_only_equivalent_methods():
    planner = DefaultGoalMethodPlanner()
    assert isinstance(planner, GoalMethodPlanner)
    methods = MethodRegistry().list_methods()
    assert {s.operation for s in methods} == {f"C0{i}" for i in range(1, 9)} | {"C10"}
    assert {s.method_id for s in methods if s.operation == "C07"} == {
        "integral", "shapley", "lmdi", "linked_shapley", "member_drilldown"}
    methods[0].required_proofs.clear()
    assert all(m.required_proofs and m.non_causal_limit for m in planner.list_methods())
    goal = AnalysisGoal(goal="locate_drivers", comparing=True)
    plan = _plan(flagship(), goal)
    assert {"C01", "C02", "C04", "C06", "C07"} <= {s.operation for s in plan.selected_steps}
    assert all(s.groups == ["channel"] for s in plan.selected_steps)
    assert {s.method_id for s in plan.selected_steps} | {r.method_id for r in plan.rejected_methods} == {
        m.method_id for m in methods}
    g = flagship()
    g.policy.ratio = None
    g.formulas[g.output].op = "multiply"
    product = _plan(g, goal)
    assert product.pruned_dominated == ["shapley"]
    assert "integral" in {s.method_id for s in product.selected_steps}
    disabled = _plan(g, goal, disabled=("integral", "C02"))
    assert "shapley" in {s.method_id for s in disabled.selected_steps}
    assert {r.method_id for r in disabled.rejected_methods if r.code == "policy_disabled"} >= {"integral", "grouped_read"}


@pytest.mark.parametrize("mismatch", ["release_fingerprint", "period", "side", "groups", "actor_domain",
                                      "source_pins_digest", "as_of", None])
def test_reuse_requires_exact_coordinates(mismatch):
    graph = flagship()
    goal = AnalysisGoal(goal="read", groups=["region", "channel"])
    coordinates = dict(observation_id="obs", release_fingerprint=digest(graph.wire()), side="target",
                       actor_domain="ledger", groups=goal.groups, source_pins_digest=digest({"source": "fixed"}),
                       period=DAY, as_of=INSTANT.astimezone(timezone(timedelta(hours=8))))
    if mismatch:
        coordinates[mismatch] = {"period": DAY.previous(), "side": "reference", "groups": list(reversed(goal.groups)),
                                 "as_of": INSTANT + timedelta(microseconds=1)}.get(mismatch, "x" * 32)
    obs = ObservationReuseRef(**coordinates)
    plan = _plan(graph, goal, existing_observations=[obs, obs])
    assert bool(plan.selected_steps[0].reused_observations) == (mismatch is None)
    assert plan.selected_steps[0].estimated_cost == (1 if mismatch else 0)
    assert AnalysisPlanV3.model_validate(plan.wire()) == plan


@pytest.mark.parametrize("budget", [{"max_plan_nodes": 1}, {"max_query_cost": 1}])
def test_budget_disclosures_and_no_invented_reads(budget):
    goal = AnalysisGoal(goal="multi_dim_discover", comparing=True, **budget)
    plan = _plan(flagship(), goal)
    assert not plan.complete and plan.unexplored_branches and all(s.strip() for s in plan.unexplored_branches)
    assert plan.explored_cost <= goal.max_query_cost and plan.explored_nodes <= goal.max_plan_nodes
    assert "C08" not in {s.operation for s in plan.selected_steps}


def _observations(base, target):
    observations = []
    for result in (base, target):
        material = result.replay_material
        observations.append(ObservationReuseRef(
            observation_id=result.plan_id, source_pins_digest=digest(material["source_pins"]),
            **{k: material[k] for k in ("release_fingerprint", "side", "period", "actor_domain", "as_of", "groups")},
        ))
    return observations


@pytest.mark.parametrize("count", [0, 1, 2])
def test_verified_observation_ids_reduce_actual_cost_and_replay_exactly(count):
    graph, query = flagship(), request()
    base, target = pair(graph)
    goal = AnalysisGoal(goal="compare", comparing=True, groups=query.groups, max_query_cost=1)
    result = analyze_v3(graph, query, target, base, goal=goal,
                        existing_observations=_observations(base, target)[:count])
    plan = AnalysisPlanV3.model_validate(result["plan"])
    if count:
        assert result["status"] == "complete" and plan.explored_cost == 2 - count
        assert result["comparison"]["value"] == "20"
    else:
        assert result["status"] == "partial" and not plan.complete and result["comparison"] is None
    assert analyze_v3(graph, query, target, base, plan=plan) == result


@pytest.mark.parametrize("forgery", ["ghost", "swap", "missing_endpoint", "actor_domain", "groups", "period",
                                     "release_fingerprint", "source_pins_digest", "as_of", "side"])
def test_observation_reuse_must_match_independent_endpoints_before_discounts(forgery):
    graph, query = flagship(), request()
    base, target = pair(graph)
    goal = AnalysisGoal(goal="compare", comparing=True, groups=query.groups, max_query_cost=1)
    obs = _observations(base, target)
    if forgery == "ghost":
        obs[0].observation_id, obs[1].observation_id = "ghost_a", "ghost_b"
    elif forgery == "swap":
        obs[0].observation_id, obs[1].observation_id = target.plan_id, base.plan_id
    elif forgery == "missing_endpoint":
        base = None
    else:
        setattr(obs[0], forgery, {"period": query.period, "as_of": INSTANT, "groups": [],
                                  "side": "target"}.get(forgery, "x" * 32))
    with pytest.raises(Refusal) as exc:
        analyze_v3(graph, query, target, base, goal=goal, existing_observations=obs)
    assert exc.value.code == "observation_mismatch"
    if forgery in {"ghost", "swap", "missing_endpoint"}:
        # Recompute a consistent preview, including its digest. Execution must
        # still corroborate both read IDs without trusting the supplied plan.
        preview = _plan(graph, goal, period=query.period, reference_period=query.reference_period,
                        source_pins_digest=digest(target.replay_material["source_pins"]), as_of=None,
                        existing_observations=obs)
        with pytest.raises(Refusal) as exc:
            analyze_v3(graph, query, target, base, plan=preview)
        assert exc.value.code == "observation_mismatch"


def test_reuse_rejects_an_id_ambiguous_across_endpoints_even_when_only_one_is_requested():
    graph, query = flagship(), request()
    base, target = pair(graph)
    base.plan_id = target.plan_id
    with pytest.raises(Refusal) as exc:
        analyze_v3(graph, query, target, base, existing_observations=_observations(base, target)[:1])
    assert exc.value.code == "observation_mismatch"


def test_disallowed_grain_never_reused_on_an_independent_parent_read():
    g = flagship()
    goal = AnalysisGoal(goal="read", groups=["region"])
    obs = ObservationReuseRef(observation_id="old", release_fingerprint=digest(g.wire()), actor_domain="ledger",
                              period=DAY, as_of=INSTANT, groups=["region"], side="target",
                              source_pins_digest=digest({"source": "fixed"}))
    plan = _plan(g, goal, disabled=("C02",), existing_observations=[obs])
    assert len(plan.selected_steps) == 1 and plan.selected_steps[0].operation == "C01"
    assert plan.selected_steps[0].groups == [] and not plan.selected_steps[0].reused_observations
    assert plan.explored_cost == 1


@pytest.mark.parametrize("method", ["integral", "shapley", "lmdi"])
def test_independent_product_uses_the_selected_method_and_discloses_its_residual(method):
    g, q = flagship(), request(groups=[])
    g.policy.ratio = None
    g.policy.compare = "difference"
    g.formulas[g.output].op = "multiply"
    g.formulas[g.output].unit = g.unit = ""
    g = DefinitionGraph.model_validate(g.wire())

    def endpoint(x, y, side):
        return _result(side, {"left": str(x), "right": str(y)}, str(x * y), graph=g, query=q, side=side)

    options = AnalysisOptions(operations=["C07"], method=method)
    result = analyze_v3(g, q, endpoint(3, 7, "target"), endpoint(2, 5, "reference"), options=options)
    view = result["views"]["C07"]
    assert view["method"] == f"formula.{method}/1"
    assert number(view["total"]) + number(view["numeric_error"]) == 11
    assert abs(number(view["numeric_error"])) < Fraction(1, 10**50)
    if method != "lmdi":
        assert [row["net"] for row in view["rows"]] == ["6", "5"]


def _dim(g, key, column=None):
    g.glossary.terms[key] = GlossaryTerm(term_id=key, display_name=key, kind="dimension")
    if column:
        g.binding.facts["f1"].term_columns[key] = column


def test_axis_discovery_rejections_dedup_temporal_and_transitive_intersection():
    a, b = _leaf_release("a", "aa"), _leaf_release("b", "bb")
    for rel in (a, b):
        g = rel.definition
        _dim(g, "region", "secret_region")
        _dim(g, "same", "secret_region")
        _dim(g, "fan")
        g.binding.relations["bad"] = EntityRelation(
            edge_id="bad", from_fact="f1", role="bad", cardinality="1:N", to_source_id="other",
            to_table="private_table", join_keys=[("eid", "id")], exposed_terms={"fan": "f"})
    _dim(a.definition, "only_a", "private")
    a, b = _wrap(a.definition, "a"), _wrap(b.definition, "b")
    middle = _combine("middle", b)
    parent = _combine("parent", a, middle)
    dag = resolve_dag(parent, _map(a, b, middle))
    discoverer = DefaultAxisDiscoverer()
    assert isinstance(discoverer, AxisDiscoverer)
    result = discoverer.discover_axes(parent.definition, bundle=dag)
    assert result.selected_axis == "region" and len(result.common_axes) == 1
    assert result.common_axes[0].fact_coverage == result.required_facts and len(result.required_facts) == 2
    excluded = {r.term_id: r.code for r in result.rejected_axes}
    assert excluded["same"] == "duplicate_alias" and excluded["only_a"] == "missing_on_fact"
    assert excluded["fan"] == "fanout_relation" and excluded["amt"] == "not_dimension"
    assert "secret" not in str(result.wire()) and "private" not in str(result.wire())
    temporal = discover_axes(_multifact("product"))
    assert any(axis.origin == "temporal_relation" and len(axis.fact_coverage) == 3 for axis in temporal.common_axes)


def _joint(data):
    graph = _leaf_release("sales", "sales").definition
    groups = ["region", "channel", "segment"][:len(data[0]) - 1]
    for key in groups:
        _dim(graph, key, key)
    graph = DefinitionGraph.model_validate(graph.wire())
    query = ExecutionRequestV2(release_id="sales", period=DAY, reference_period=DAY.previous(), groups=groups)

    def point(side):
        rows = []
        for *members, net in data:
            value = net if side == "target" else "0"
            rows.append({"members": members, "groups": dict(zip(groups, members, strict=True)), "value": value,
                         "operands": {"m1": value}, "support": {"f1": 3}})
        total = exact(sum(number(r["value"]) for r in rows))
        raw = _result(side, {"m1": total}, total, rows, graph=graph, query=query, side=side,
                      source_pins={"src1": "snap_f1"}, parent_support={"f1": 3 * len(rows)})
        return execution_endpoint(graph, raw, groups, request=query, side=side)

    base, target = point("reference"), point("target")
    return graph, contributions(graph, base, target, ratio=False), base, target


@pytest.mark.parametrize("quota", [1, 3, 100])
def test_safe_bound_reserves_cancelling_children_under_tight_budget_and_preserves_whitespace(quota):
    g, table, b, t = _joint([("A", "WEB", "1000"), (" E ", "WEB", "50"), (" E ", "STORE", "-50")])
    result = search_v3(g, table, Search(limit=3, max_candidates=3), base=b, target=t, cancellation_budget=quota)
    assert MultiDimSearchResult.model_validate(result.wire()) == result
    assert result.visited == result.eligible == 3 and result.marginal_cancellation_reserved == 1
    assert not result.complete and "已检查范围内" in result.scope_disclosure
    assert result.searched_axes == [["region"], ["region", "channel"]] and result.unvisited_axes == [["channel"]]
    parent = next(c for c in result.candidates if c.reserved_for_cancellation)
    assert parent.predicate == {"region": " E "} and parent.labels == [" E "]
    assert (parent.global_net, parent.abs_upper_bound, parent.cancellation_ratio) == ("0", "100", "1")
    assert {c.global_net for c in result.candidates if len(c.predicate) == 2} == {"50", "-50"}
    assert result.coverage.basis == "global" and result.coverage.covered == [0, 1]
    assert result.coverage.union == "0" and result.coverage.uncovered == "1000"


def test_global_search_mask_exact_ties_partial_axis_and_empty_support():
    g, table, b, t = _joint([("A", "W", "1/3"), ("B", "S", "1/3")])
    all_rows = search_v3(g, table, Search(), base=b, target=t)
    limited = search_v3(g, table, Search(limit=2), base=b, target=t)
    assert limited.complete and limited.cutoff_ties == 4 and limited.visited == 6
    assert all(c.rank == 1 for c in limited.candidates)
    masked = search_v3(g, table, Search(), base=b, target=t,
                       display=DisplaySpec(filters=[dict(dimension="region", members=["A"])], limit=1))
    assert masked.search_scope == "global" and masked.certified_cells == all_rows.certified_cells
    assert masked.visited == masked.eligible == all_rows.visited
    assert masked.coverage.uncovered == masked.coverage.union == "1/3"
    assert masked.candidates[0] in all_rows.candidates
    partial = search_v3(g, table, Search(max_candidates=5), base=b, target=t)
    assert not partial.complete and not partial.unvisited_axes and partial.visited == 5
    unsupported = search_v3(g, table, Search(support=4), base=b, target=t)
    assert unsupported.unsupported == unsupported.visited == 6 and unsupported.coverage is None
    with pytest.raises(Refusal):
        search_v3(g, {**table, "display": {}}, Search(), base=b, target=t)
    with pytest.raises(Refusal):
        search_v3(g, {**table, "rows": table["rows"][:1]}, Search(), base=b, target=t)
    with pytest.raises(Refusal):
        search_v3(g, {**table, "total": "1"}, Search(), base=b, target=t)
    with pytest.raises(Refusal):
        search_v3(g, table, Search(), base={"cells": b["cells"]}, target={"cells": t["cells"]})


@pytest.mark.parametrize("quota", [1, 3])
def test_cancellation_reservation_refines_through_zero_pair_projections(quota):
    data = [(*coords, "50" if coords.count("A") % 2 else "-50") for coords in product("AB", repeat=3)]
    g, table, b, t = _joint(data)
    result = search_v3(g, table, Search(depth=3, limit=3, max_candidates=3),
                       base=b, target=t, cancellation_budget=quota)
    assert result.visited == result.eligible == 3
    assert result.marginal_cancellation_reserved == 1
    assert not result.complete and "已检查范围内" in result.scope_disclosure
    parent = next(c for c in result.candidates if c.reserved_for_cancellation)
    assert (parent.global_net, parent.cancellation_ratio, parent.abs_upper_bound) == ("0", "1", "200")
    children = [c for c in result.candidates if len(c.predicate) == 3]
    assert {c.global_net for c in children} == {"50", "-50"}
    assert all(parent.predicate.items() <= c.predicate.items() for c in children)
    assert result.coverage.union == result.coverage.uncovered == "0"
    assert len(result.searched_axes) == 2 and len(result.unvisited_axes) == 5


@pytest.mark.parametrize("ratio", [True, False])
@pytest.mark.parametrize("tamper", ["nets", "unit", "support", "endpoint"])
def test_search_reconciles_each_movement_and_unit_independently_of_the_supplied_table(ratio, tamper):
    if ratio:
        graph, query = flagship(), request(groups=["region", "channel"])
        base, target = (execution_endpoint(graph, result, query.groups, request=query)
                        for result in pair(graph, groups=query.groups))
        table = contributions(graph, base, target, ratio=True)
    else:
        graph, table, base, target = _joint([("E", "W", "10"), ("S", "W", "10")])
    certified = search_v3(graph, table, Search(), base=base, target=target)
    assert [cell.net for cell in certified.certified_cells] == ["10", "10"]
    assert max(number(c.abs_upper_bound) for c in certified.candidates) == 20
    if tamper == "nets":
        table["rows"][0]["net"], table["rows"][1]["net"] = "1000010", "-999990"
        assert sum(number(row["net"]) for row in table["rows"]) == number(table["total"])
    elif tamper == "support":
        table["rows"][0]["support"][0] += 1
    elif tamper == "unit":
        table["unit"] = "fabricated"
    else:
        target["cells"][0]["value"] = "0"
    with pytest.raises(Refusal) as exc:
        search_v3(graph, table, Search(), base=base, target=target)
    assert exc.value.code == "membership_gap"


def test_v3_replays_a_bound_plan_and_rejects_forged_coordinates_or_steps():
    q = request(groups=["region", "channel"])
    graph = flagship()
    base, target = pair(graph, groups=q.groups)
    goal = AnalysisGoal(goal="multi_dim_discover", groups=q.groups, comparing=True, preferred_methods=["C07"])
    result = METHODS[EDITION_V3](graph, q, target, base, goal=goal)
    assert result["edition"] == "tae.graph/3.0.0" and result["status"] == "complete"
    assert set(result["views"]) == {"C06", "C07", "C08"}
    assert result["views"]["C08"]["coverage"]["union"] == "20"
    assert result["views"]["C07"]["drilldown"]["total"] == "20"
    assert result["axis_discovery"]["selected_axis"] == "channel"
    plan = AnalysisPlanV3.model_validate(result["plan"])
    assert result == analyze_v3(graph, q, target, base, plan=plan)
    plan.actor_domain = "elsewhere"
    with pytest.raises(Refusal) as exc:
        analyze_v3(graph, q, target, base, plan=plan)
    assert exc.value.code == "plan_mismatch"
    plan.actor_domain = "ledger"
    plan.selected_steps.pop()
    with pytest.raises(Refusal):
        analyze_v3(graph, q, target, base, plan=plan)


def test_shared_product_preserves_linked_parent_and_separate_member_view():
    g, q, t, b = _aligned("product")
    result = analyze_v3(g, q, t, b, options=AnalysisOptions(operations=["C07", "C08"]))
    view = result["views"]["C07"]
    assert view["method"] == "formula.linked_shapley/1"
    assert view["rows"][0]["member_nodes"] == ["fill", "load"]
    assert view["linked_player_groups"][0]["shared_primitives"] == ["plan"]
    assert view["total"] == view["drilldown"]["total"] == "40/3"
    assert result["status"] == "partial" and result["receipts"]["C06"]["issue"]["code"] == "undefined_intermediate"
    explicit = analyze_v3(g, q, t, b, options=AnalysisOptions(operations=["C07"], method="shapley"))
    assert explicit["views"]["C07"]["method"] == "formula.linked_shapley/1"
    assert "linked_shapley" in {step["method_id"] for step in explicit["needs"]}
    primitive = analyze_v3(g, q, t, b, options=AnalysisOptions(operations=["C07"], players="underlying"))
    assert "shapley" in {step["method_id"] for step in primitive["needs"]}
    assert {r["key"]: r["net"] for r in primitive["views"]["C07"]["rows"]} == {
        "actual": "40/3", "plan": "0", "capacity": "0"}


@pytest.mark.parametrize("required", [False, True])
def test_failed_required_member_drilldown_is_partial_without_losing_the_parent(required):
    graph, query = flagship(), request()
    base, target = pair(graph)
    target.full_partitions[0]["region"] = "NEW"
    target.replay_material["partition_digest"] = digest(target.full_partitions)
    goal = AnalysisGoal(goal="formula_decompose", comparing=True, groups=query.groups,
                        preferred_methods=["member_drilldown"] if required else [])
    result = analyze_v3(graph, query, target, base, goal=goal)
    assert result["views"]["C07"]["total"] == result["comparison"]["value"] == "20"
    assert result["views"]["C07"]["drilldown_issue"]["code"] == "unproved_absence"
    assert "C07" in {c["kind"] for c in result["claims"]} and "C07" not in result["missing"]
    assert result["status"] == ("partial" if required else "complete")
    assert ("member_drilldown" in result["missing"]) == required
    assert any(c["code"] == "unproved_absence" and c["subject"] == "member_drilldown"
               for c in result["checks"]) == required


def test_bitemporal_method_requires_approved_crossed_evidence():
    evidence = _bitemporal()
    for key in ("00", "01", "10", "11"):
        getattr(evidence, "cell_" + key).replay_material["groups"] = []
    evidence = BiTemporalEvidence.model_validate(evidence.wire())
    current = evidence.current_release
    q = ExecutionRequestV2(release_id=current.release_id, period=evidence.period, purpose="restate",
                           as_of=evidence.as_of_after, scope_filters=evidence.cell_11.replay_material["scope_filters"])
    goal = AnalysisGoal(goal="restate")
    result = analyze_v3(current, q, evidence.cell_11, version=evidence, goal=goal)
    assert result["views"]["C10"]["total_delta"] == "40"
    assert result["views"]["C10"]["data_revision_delta"] == "35/2"
    assert analyze_v3(current, q, evidence.cell_11, goal=goal)["missing"] == ["C10"]


@pytest.mark.parametrize("axis", ["0", "1"])
@pytest.mark.parametrize("unproved", ["0", "2000000"])
def test_c10_rejects_unproved_child_totals_on_either_rule_axis(axis, unproved):
    evidence = _bitemporal()
    rel = evidence.original_release if axis == "0" else evidence.current_release
    graph = rel.definition
    graph.formulas["extra"] = _ref("extra", _leaf_release("extra", "adjustment", unit=graph.unit))
    graph.formulas["adjusted"] = FormulaNode(node_id="adjusted", label="调整后", op="add", inputs=["amt", "extra"])
    graph.output = "adjusted"
    rel.fingerprint = digest(graph.wire())
    for key in ("00", "01", "10", "11"):
        cell = getattr(evidence, "cell_" + key)
        cell.replay_material["groups"] = []
        if key[0] == axis:
            cell.replay_material.update(release_fingerprint=rel.fingerprint, graph_fingerprint=digest(graph.wire()))
            cell.parent_operands["extra"] = unproved if key[1] == "1" else "0"
            cell.parent_total = exact(number(cell.parent_total) + number(cell.parent_operands["extra"]))
    evidence = BiTemporalEvidence.model_validate(evidence.wire())
    with pytest.raises(Refusal) as exc:
        execution_parent(graph, getattr(evidence, "cell_" + axis + "1"), release=rel)
    assert exc.value.code == "unresolved_metric"
    with pytest.raises(Refusal) as exc:
        restate_bitemporal(evidence)
    assert exc.value.code == "unresolved_metric"
    with pytest.raises(Refusal) as exc:
        allocate(graph, {"10": {"value": "0"}, "11": {"value": unproved}}, "restate")
    assert exc.value.code == "unresolved_metric"
    with pytest.raises(Refusal) as exc:
        allocate_v2(evidence.original_release, evidence.current_release,
                    {"10": evidence.cell_10, "11": evidence.cell_11}, "restate")
    assert exc.value.code == "unresolved_metric"
    if axis == "0":
        current = evidence.current_release
        query = ExecutionRequestV2(release_id=current.release_id, period=evidence.period, purpose="restate",
                                   as_of=evidence.as_of_after,
                                   scope_filters=evidence.cell_11.replay_material["scope_filters"])
        result = analyze_v3(current, query, evidence.cell_11, version=evidence, goal=AnalysisGoal(goal="restate"))
        assert result["status"] == "partial" and result["missing"] == ["C10"]
        assert result["receipts"]["C10"]["issue"]["code"] == "unresolved_metric"
        assert "C10" not in result["views"]


async def _sqlite_pair(tmp_path, *, nonadditive=False, misaligned=False, filtered=False, shape="rate"):
    hybrid = shape == "hybrid"
    database = tmp_path / "sales.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE tbl1 (d DATE, eid TEXT, region TEXT, amt INTEGER, cost INTEGER, wm TEXT)")
        db.executemany("INSERT INTO tbl1 VALUES (?,?,?,?,?, '2026-02-01T00:00:00Z')", [
            ("2026-01-01", "1", "east", 60, 30), ("2026-01-01", "2", "west", 40, 30),
            ("2026-01-02", "3", "east", 90, 50), ("2026-01-02", "4", "west", 60, 45 if hybrid else 25),
        ])
    db.close()
    src = SimpleNamespace(id="src1", name="live", kind="sqlite", enabled=True, readonly=True, origin="manual",
                          options={}, host=None, port=None, username=None, password=None,
                          database=str(database), schema_cache=None)
    principal = SimpleNamespace(username="tester", user_id="u1", key_id="k1", mode="user", role="admin", groups=())
    executor = PlanExecutor({"src1": src}, principal=principal)
    rev = _leaf_release("r", "revenue", snapshot_id=None)
    cost = _leaf_release("c", "expense", snapshot_id=None)
    _dim(rev.definition, "region", "region")
    _dim(cost.definition, "region", "eid" if misaligned else "region")
    cost.definition.binding.facts["f1"].term_columns["amt"] = "cost"
    if nonadditive:
        cost.definition.operands["m1"].op = "max"
    if filtered or hybrid:
        cost.definition.operands["m1"].domain = "positive"
        cost.definition.operands["m1"].where = PredicateExpr(
            op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"]))
    rev, cost = _wrap(rev.definition, "r"), _wrap(cost.definition, "c")
    parent = _pure_composite(rev, cost)
    if shape == "triple":
        graph = parent.definition
        graph.formulas["profit"] = FormulaNode(node_id="profit", label="双倍收入", op="add", inputs=["rev", "rev"])
        graph.formulas["rate"] = FormulaNode(node_id="rate", label="合计", op="add", inputs=["profit", "rev", "cost"])
        parent = _wrap(graph, parent.release_id)
    if hybrid:
        graph = cost.definition.model_copy(deep=True)
        graph.unit = ""
        graph.formulas = {"rev": _ref("rev", rev),
                          "out": FormulaNode(node_id="out", label="乘积", op="multiply", inputs=["m1", "rev"])}
        graph.output = "out"
        parent = _wrap(graph, "hybrid")
    dag = resolve_dag(parent, _map(rev, cost))
    q = ExecutionRequestV2(release_id=parent.release_id, period=DAY, reference_period=DAY.previous(), groups=["region"])
    wm = datetime(2026, 2, 1, tzinfo=UTC)

    def parent_value(r, c):
        if hybrid:
            return exact(r * c)
        if shape == "triple":
            return exact(3 * r + c)
        return exact((r - c) / r)

    async def side_result(side, period):
        children, pins, locals_by_rid = {}, [], {}
        for key, rel in ({"rev": rev} if hybrid else {"rev": rev, "cost": cost}).items():
            child_q = q.model_copy(update={"release_id": rel.release_id})
            child = await executor.run(rel.definition, child_q, release_fingerprint=rel.fingerprint, side=side)
            children[rel.release_id] = child
            pins.append(MetricDependencyPin(
                release_id=rel.release_id, object_id=rel.definition.object_id, version=1,
                release_fingerprint=rel.fingerprint, graph_fingerprint=rel.fingerprint,
                referenced_nodes=[f"{parent.release_id}:{key}"], unit="CNY", achieved_level="L2",
                source_pins=executor.source_pins, latest_closed_watermark=wm, parent_total=child.parent_total,
            ))
        closure = CommonWatermarkClosure(
            parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint,
            period=period, dependencies=pins, common_watermark=wm, minimum_achieved_level="L2",
            parent_has_local_facts=hybrid,
            parent_local_watermark=wm if hybrid else None,
            parent_local_achieved_level="L2" if hybrid else None,
        )
        if hybrid:
            local = local_fact_subgraph(parent.definition)
            expense_result = await executor.run(local, q, release_fingerprint=digest(local.wire()), side=side)
            locals_by_rid[parent.release_id] = expense_result
        else:
            expense_result = children["c"]
        revenue, expense = number(children["r"].parent_total), number(expense_result.parent_total)
        partitions = {rid: {row["groups"]["region"]: row["value"] for row in child.full_partitions}
                      for rid, child in (("r", children["r"]), ("c", expense_result))}
        rows = []
        for region in sorted(partitions["r"].keys() & partitions["c"].keys()):
            r, c = partitions["r"][region], partitions["c"][region]
            rows.append({"members": [region], "groups": {"region": region}, "operands": {"m1": c} if hybrid else {},
                         "metric_ref_values": {"rev": r} if hybrid else {"rev": r, "cost": c},
                         "support": {"r:f1": 1, ("f1" if hybrid else "c:f1"): 1},
                         "value": parent_value(number(r), number(c))})
        parent_result = ExecutionResultV2(
            plan_id="composite_" + side, parent_total=parent_value(revenue, expense), full_partitions=rows,
            parent_operands=expense_result.parent_operands if hybrid else {},
            assurance=expense_result.assurance if hybrid else AssuranceReceipt(
                requested_level="L2", achieved_level="L2", trust_label="L2 closed", control_digest=digest(closure.wire())),
            replay_material={**execution_coordinates(parent.definition, q, side), "actor_domain": executor.actor_domain,
                             "release_fingerprint": parent.fingerprint, "source_pins": executor.source_pins,
                             "metric_ref_values": ({"rev": exact(revenue)} if hybrid else
                                                   {"rev": exact(revenue), "cost": exact(expense)}),
                             "partition_digest": digest(rows), "partition_complete": not misaligned},
        )
        return CompositeExecutionResultV3(dag=dag, parent_result=parent_result, child_results=children,
                                           hybrid_local_results=locals_by_rid,
                                           watermark_closure=closure)

    return parent, q, await side_result("target", DAY), await side_result("reference", DAY.previous())


async def test_composite_real_grouped_sqlite_replay_and_transitive_primitive_players(tmp_path):
    release, query, t, b = await _sqlite_pair(tmp_path)
    frozen = digest([t.wire(), b.wire()])
    result = analyze_v3(release, query, t, b, options=AnalysisOptions(operations=["C06", "C07"]))
    assert result["status"] == "complete" and result["comparison"]["value"] == "1/10"
    formula = result["views"]["C07"]
    assert formula["method"] == "formula.linked_shapley/1" and formula["states"] == ["2/5", "1/2"]
    assert result["views"]["C06"]["total"] == formula["total"] == formula["drilldown"]["total"] == "1/10"
    assert len(formula["drilldown"]["rows"]) == 2
    primitive = analyze_v3(release, query, t, b, options=AnalysisOptions(operations=["C07"], players="underlying"))
    view = primitive["views"]["C07"]
    assert view["method"] == "formula.shapley/1" and view["evaluations"] == 4
    assert {row["key"] for row in view["rows"]} == {"r:m1", "c:m1"}
    assert sum(number(row["net"]) for row in view["rows"]) == Fraction(1, 10)
    assert digest([t.wire(), b.wire()]) == frozen
    with pytest.raises(Refusal):
        analyze_v3(release, query, t.parent_result, b.parent_result, bundle=t.dag)
    t.child_results["r"].parent_operands["m1"] = "9999"
    with pytest.raises(Refusal) as exc:
        analyze_v3(release, query, t, b)
    assert exc.value.code == "invalid_composite"


@pytest.mark.parametrize("problem", ["nonadditive", "misaligned"])
async def test_composite_drilldown_refusal_preserves_verified_parent(tmp_path, problem):
    release, query, t, b = await _sqlite_pair(tmp_path, **{problem: True})
    result = analyze_v3(release, query, t, b, options=AnalysisOptions(operations=["C07"]))
    view = result["views"]["C07"]
    assert view["total"] == result["comparison"]["value"]
    assert "drilldown" not in view and view["drilldown_issue"]["code"] == (
        "nonadditive_input" if problem == "nonadditive" else "unaligned_members")
    assert "C07" in {c["kind"] for c in result["claims"]} and "C07" not in result["missing"]
    required = AnalysisGoal(goal="formula_decompose", comparing=True, groups=query.groups,
                            preferred_methods=["C07.member_drilldown"])
    report = analyze_v3(release, query, t, b, goal=required)
    assert report["status"] == "partial" and report["missing"] == [*result["missing"], "member_drilldown"]
    assert report["views"]["C07"]["total"] == view["total"]
    assert report["views"]["C07"]["drilldown_issue"] == view["drilldown_issue"]


async def test_positive_row_domain_respects_a_verified_empty_filtered_aggregate(tmp_path):
    release, query, t, b = await _sqlite_pair(tmp_path, filtered=True)
    assert b.child_results["c"].parent_total == "0"
    with pytest.raises(Refusal) as exc:
        evaluate(b.dag.resolved_releases["c"].definition, {"m1": Fraction()})
    assert exc.value.code == "measure_domain"
    result = analyze_v3(release, query, t, b, options=AnalysisOptions(operations=["C07"], players="underlying"))
    view = result["views"]["C07"]
    assert view["total"] == view["drilldown"]["total"] == "-1/3"
    assert view["states"][0] == "1" and view["states"][-1] == "2/3"



async def test_hybrid_integral_uses_the_same_certified_filtered_zero_as_guarded_shapley(tmp_path):
    release, q, t, b = await _sqlite_pair(tmp_path, shape="hybrid")
    assert b.parent_result.parent_operands == {"m1": "0"} and t.parent_result.parent_operands == {"m1": "95"}
    views = []
    for method in ("integral", "shapley"):
        result = analyze_v3(release, q, t, b, options=AnalysisOptions(operations=["C07"], method=method))
        view = result["views"]["C07"]
        assert view["method"] == f"formula.{method}/1"
        assert view["total"] == view["drilldown"]["total"] == result["comparison"]["value"] == "14250"
        assert view["states"][0] == "0" and view["states"][-1] == "14250"
        views.append(view)
    assert views[0]["rows"] == views[1]["rows"]
    assert views[0]["states_hash"] == views[1]["states_hash"]
    graph = release.definition
    base, target = (execution_endpoint(graph, res, q.groups, request=q) for res in (b, t))
    assert base["certified_zeros"] == ["m1"]
    with pytest.raises(Refusal) as exc:
        formula_v3(graph, base, target, AnalysisOptions(method="lmdi"), bundle=t.dag)
    assert exc.value.code == "lmdi_domain"
    base["parent"]["states"]["m1"].pop("certified_zero")
    with pytest.raises(Refusal) as exc:
        formula_v3(graph, base, target, AnalysisOptions(method="integral"), bundle=t.dag)
    assert exc.value.code == "measure_domain"
    base["parent"]["states"]["m1"]["certified_zero"] = True
    base["parent"]["states"]["m1"]["value"] = "-1"
    with pytest.raises(Refusal) as exc:
        formula_v3(graph, base, target, AnalysisOptions(method="integral"), bundle=t.dag)
    assert exc.value.code == "measure_domain"


async def test_mutable_group_annotations_cannot_reallocate_under_the_same_dag_or_replay_plan(tmp_path):
    release, q, target, base = await _sqlite_pair(tmp_path, shape="triple")
    graph = release.definition
    goal = AnalysisGoal(goal="formula_decompose", comparing=True, groups=q.groups)
    result = analyze_v3(release, q, target, base, goal=goal)
    plan = AnalysisPlanV3.model_validate(result["plan"])
    canonical = linked_player_groups(graph, target.dag)
    assert canonical[0].member_nodes == ["profit", "rev"]
    assert [r["net"] for r in result["views"]["C07"]["rows"]] == ["150", "15"]
    proof = execution_endpoint(graph, target, q.groups, request=q)["partition"]
    groups = [g.wire() for g in canonical]
    assert proof["linked_groups_digest"] == digest(groups)
    assert plan.plan_id == digest([digest(graph.wire()), target.dag.dependency_digest, "direct", groups,
                                   plan.model_dump(mode="json", exclude={"plan_id"})])
    for edit in ("append", "remove", "rename"):
        t, b = target.model_copy(deep=True), base.model_copy(deep=True)
        for endpoint in (t, b):
            group = endpoint.dag.linked_player_groups[0]
            if edit == "append":
                group.member_nodes.append("cost")
            elif edit == "remove":
                endpoint.dag.linked_player_groups.clear()
            else:
                group.group_id = "forged"
            assert MetricDagBundle.model_validate(endpoint.dag.wire()).dependency_digest == target.dag.dependency_digest
            assert linked_player_groups(graph, endpoint.dag) == canonical
        with pytest.raises(Refusal) as exc:
            analyze_v3(release, q, t, b, plan=plan)
        assert exc.value.code == "player_mismatch"
        with pytest.raises(Refusal) as exc:
            _plan(graph, goal, bundle=t.dag)
        assert exc.value.code == "player_mismatch"
    assert analyze_v3(release, q, target, base, plan=plan) == result


@pytest.mark.parametrize("change", [
    {"missing_days": [DAY.start]}, {"missing_keys_count": 1}, {"extra_keys_count": 1}, {"duplicate_keys_count": 1},
    {"verified_empty_days": [DAY.end]}, {"verified_empty_days": [DAY.start], "allow_empty_days": False},
    {"verified_empty_days": [DAY.start]}, {"verified_empty_days": [DAY.start, DAY.start]},
])
async def test_pure_composite_parent_receipt_must_prove_complete_coverage(tmp_path, change):
    release, q, target, base = await _sqlite_pair(tmp_path)
    target.parent_result.assurance = target.parent_result.assurance.model_copy(update=change)
    target = CompositeExecutionResultV3.model_validate(target.wire())
    with pytest.raises(Refusal) as exc:
        analyze_v3(release, q, target, base, options=AnalysisOptions(operations=["C06", "C07"]))
    assert exc.value.code == "incomplete"



async def test_nested_pure_child_receipt_is_checked_even_when_root_and_fact_receipts_are_valid(tmp_path):
    child, q, target, _ = await _sqlite_pair(tmp_path)
    root = _combine("wrapper", child)
    query = q.model_copy(update={"release_id": root.release_id})
    dag = resolve_dag(root, {**target.dag.resolved_releases, child.release_id: child})
    raw, closure = target.parent_result, target.watermark_closure
    pin = MetricDependencyPin(
        release_id=child.release_id, object_id=child.definition.object_id, version=child.version,
        release_fingerprint=child.fingerprint, graph_fingerprint=digest(child.definition.wire()),
        referenced_nodes=["wrapper:x0"], unit="", achieved_level="L2",
        source_pins=raw.replay_material["source_pins"], latest_closed_watermark=closure.common_watermark,
        parent_total=raw.parent_total,
    )
    closure = closure.model_copy(update={"parent_release_id": root.release_id, "parent_fingerprint": root.fingerprint,
                                         "dependencies": [*closure.dependencies, pin]})
    rows = [{**r, "metric_ref_values": {"x0": r["value"]}} for r in raw.full_partitions]
    outer = ExecutionResultV2(
        plan_id="outer_plan", parent_total=raw.parent_total, full_partitions=rows, assurance=raw.assurance.model_copy(),
        replay_material={**raw.replay_material, **execution_coordinates(root.definition, query, "target"),
                         "release_fingerprint": root.fingerprint, "metric_ref_values": {"x0": raw.parent_total},
                         "partition_digest": digest(rows)},
    )
    composite = CompositeExecutionResultV3(
        dag=dag, parent_result=outer, child_results={**target.child_results, child.release_id: raw},
        watermark_closure=closure,
    )
    assert execution_endpoint(root.definition, composite, q.groups, request=query)["parent"]["value"] == "1/2"
    raw.assurance.duplicate_keys_count = 1
    assert outer.assurance.duplicate_keys_count == 0
    with pytest.raises(Refusal) as exc:
        execution_endpoint(root.definition, composite, q.groups, request=query)
    assert exc.value.code == "incomplete"


@pytest.mark.parametrize("owner", ["hybrid", "leaf"])
async def test_incomplete_fact_backed_receipts_block_composite_claims(tmp_path, owner):
    release, q, target, base = await _sqlite_pair(tmp_path, shape="hybrid")
    result = target.parent_result if owner == "hybrid" else target.child_results["r"]
    result.assurance = result.assurance.model_copy(update={"missing_days": [DAY.start]})
    with pytest.raises(Refusal) as exc:
        analyze_v3(release, q, target, base)
    assert exc.value.code in {"invalid_composite", "incomplete"}
