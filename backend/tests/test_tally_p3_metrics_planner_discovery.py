"""Phase 3 analysis from pinned graphs, verified child executions and global partitions."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from types import SimpleNamespace

import pytest

from app.tally.contracts import AnalysisOptions, Period, Refusal, Search, digest, exact, number
from app.tally.tae.analysis import EDITION_V3, METHODS, analyze_v3
from app.tally.tae.axes import DefaultAxisDiscoverer, discover_axes
from app.tally.tae.formula import linked_shapley, shapley
from app.tally.tae.planner import DefaultGoalMethodPlanner, MethodRegistry, plan_analysis
from app.tally.tae.search import search_v3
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
    ObservationReuseRef, PhysicalBindingV2, PredicateExpr, PredicateLeaf, ReleaseWrapperV2,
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
    rows = [dict(members=[a, b], labels=[a, b], support=[3, 3], net=n) for a, b, n in data]
    table = dict(groups=["region", "channel"], unit="CNY", rows=rows, scope="global", check="verified",
                 total=exact(sum(number(r["net"]) for r in rows)))
    endpoint = {"cells": [dict(members=r["members"], support=3) for r in rows]}
    return table, endpoint


def test_safe_bound_reserves_cancelling_children_under_tight_budget_and_preserves_whitespace():
    table, ep = _joint([("A", "WEB", "1000"), (" E ", "WEB", "50"), (" E ", "STORE", "-50")])
    result = search_v3(flagship(), table, Search(limit=3, max_candidates=3), base=ep, target=ep)
    assert MultiDimSearchResult.model_validate(result.wire()) == result
    assert result.visited == result.eligible == 3 and result.marginal_cancellation_reserved == 1
    assert not result.complete and "已检查范围内" in result.scope_disclosure
    assert result.searched_axes == [["region"], ["region", "channel"]] and result.unvisited_axes == [["channel"]]
    parent = next(c for c in result.candidates if c.reserved_for_cancellation)
    assert parent.predicate == {"region": " E "} and parent.labels == [" E "]
    assert (parent.global_net, parent.abs_upper_bound, parent.cancellation_ratio) == ("0", "100", "1")
    assert {c.global_net for c in result.candidates if len(c.predicate) == 2} == {"50", "-50"}
    assert result.coverage.basis == "global" and result.coverage.covered == [1, 2]
    assert result.coverage.union == "0" and result.coverage.uncovered == "1000"


def test_global_search_mask_exact_ties_partial_axis_and_empty_support():
    table, ep = _joint([("A", "W", "1/3"), ("B", "S", "1/3")])
    all_rows = search_v3(flagship(), table, Search(), base=ep, target=ep)
    limited = search_v3(flagship(), table, Search(limit=2), base=ep, target=ep)
    assert limited.complete and limited.cutoff_ties == 4 and limited.visited == 6
    assert all(c.rank == 1 for c in limited.candidates)
    masked = search_v3(flagship(), table, Search(), base=ep, target=ep,
                       display=DisplaySpec(filters=[dict(dimension="region", members=["A"])], limit=1))
    assert masked.search_scope == "global" and masked.certified_cells == all_rows.certified_cells
    assert masked.visited == masked.eligible == all_rows.visited
    assert masked.coverage.uncovered == masked.coverage.union == "1/3"
    assert masked.candidates[0] in all_rows.candidates
    partial = search_v3(flagship(), table, Search(max_candidates=5), base=ep, target=ep)
    assert not partial.complete and not partial.unvisited_axes and partial.visited == 5
    unsupported = search_v3(flagship(), table, Search(support=4), base=ep, target=ep)
    assert unsupported.unsupported == unsupported.visited == 6 and unsupported.coverage is None
    with pytest.raises(Refusal):
        search_v3(flagship(), {**table, "display": {}}, Search(), base=ep, target=ep)
    with pytest.raises(Refusal):
        search_v3(flagship(), {**table, "rows": table["rows"][:1]}, Search(), base=ep, target=ep)
    with pytest.raises(Refusal):
        search_v3(flagship(), {**table, "total": "1"}, Search(), base=ep, target=ep)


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


async def _sqlite_pair(tmp_path, *, nonadditive=False, misaligned=False, filtered=False):
    database = tmp_path / "sales.sqlite"
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE tbl1 (d DATE, eid TEXT, region TEXT, amt INTEGER, cost INTEGER, wm TEXT)")
        db.executemany("INSERT INTO tbl1 VALUES (?,?,?,?,?, '2026-02-01T00:00:00Z')", [
            ("2026-01-01", "1", "east", 60, 30), ("2026-01-01", "2", "west", 40, 30),
            ("2026-01-02", "3", "east", 90, 50), ("2026-01-02", "4", "west", 60, 25),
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
    if filtered:
        cost.definition.operands["m1"].domain = "positive"
        cost.definition.operands["m1"].where = PredicateExpr(
            op="leaf", leaf=PredicateLeaf(term_id="amt", op="gt", values=["30"]))
    rev, cost = _wrap(rev.definition, "r"), _wrap(cost.definition, "c")
    parent = _pure_composite(rev, cost)
    dag = resolve_dag(parent, _map(rev, cost))
    q = ExecutionRequestV2(release_id=parent.release_id, period=DAY, reference_period=DAY.previous(), groups=["region"])
    wm = datetime(2026, 2, 1, tzinfo=UTC)

    async def side_result(side, period):
        children, pins = {}, []
        for key, rel in (("rev", rev), ("cost", cost)):
            child_q = q.model_copy(update={"release_id": rel.release_id})
            child = await executor.run(rel.definition, child_q, release_fingerprint=rel.fingerprint, side=side)
            children[rel.release_id] = child
            pins.append(MetricDependencyPin(
                release_id=rel.release_id, object_id=rel.definition.object_id, version=1,
                release_fingerprint=rel.fingerprint, graph_fingerprint=rel.fingerprint,
                referenced_nodes=[f"{parent.release_id}:{key}"], unit="CNY", achieved_level="L2",
                source_pins=executor.source_pins, latest_closed_watermark=wm, parent_total=child.parent_total,
            ))
        closure = CommonWatermarkClosure(parent_release_id=parent.release_id, parent_fingerprint=parent.fingerprint,
                                         period=period, dependencies=pins, common_watermark=wm, minimum_achieved_level="L2")
        revenue, expense = (number(children[rid].parent_total) for rid in ("r", "c"))
        partitions = {rid: {row["groups"]["region"]: row["value"] for row in child.full_partitions}
                      for rid, child in children.items()}
        rows = []
        for region in sorted(partitions["r"].keys() & partitions["c"].keys()):
            r, c = partitions["r"][region], partitions["c"][region]
            rows.append({"members": [region], "groups": {"region": region}, "operands": {},
                         "metric_ref_values": {"rev": r, "cost": c}, "support": {"r:f1": 1, "c:f1": 1},
                         "value": exact((number(r) - number(c)) / number(r))})
        parent_result = ExecutionResultV2(
            plan_id="composite_" + side, parent_total=exact((revenue - expense) / revenue), full_partitions=rows,
            assurance=AssuranceReceipt(requested_level="L2", achieved_level="L2",
                                       trust_label="L2 closed", control_digest=digest(closure.wire())),
            replay_material={**execution_coordinates(parent.definition, q, side), "actor_domain": executor.actor_domain,
                             "release_fingerprint": parent.fingerprint, "source_pins": executor.source_pins,
                             "metric_ref_values": {"rev": exact(revenue), "cost": exact(expense)},
                             "partition_digest": digest(rows), "partition_complete": not misaligned},
        )
        return CompositeExecutionResultV3(dag=dag, parent_result=parent_result, child_results=children,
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
