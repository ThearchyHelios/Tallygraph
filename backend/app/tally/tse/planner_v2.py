"""Lower a released graph to fact-local branches and a shared semantic tail."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..contracts import Refusal, digest, require
from ..v2_contracts import (
    AggregateAccumulator, AggregateNode, AlignNode, AssuranceCheckNode, DefinitionGraph,
    DisplayProjectNode, ExecutionRequestV2, FilterNode, FormulaEvalNode, JoinNode,
    LogicalNode, LogicalPlan, PredicateExpr, ScanNode,
)
from ..v2_contracts.tsm_ir import _validate_literal_domain
from .calendar import resolve

Side = Literal["target", "reference", "trial"]


@dataclass(frozen=True)
class Branch:
    scan: ScanNode
    joins: tuple[JoinNode, ...]
    population: FilterNode | None
    aggregate: AggregateNode

    @property
    def nodes(self) -> list[str]:
        return [self.scan.node_id, *(j.node_id for j in self.joins),
                *([self.population.node_id] if self.population else []), self.aggregate.node_id]


def branches(logical: LogicalPlan) -> list[Branch]:
    result = []
    for node in logical.nodes.values():
        if not isinstance(node, AggregateNode):
            continue
        current = logical.nodes[node.input_id]
        population = current if isinstance(current, FilterNode) else None
        if population:
            current = logical.nodes[population.input_id]
        joins = []
        while isinstance(current, JoinNode):
            joins.append(current)
            current = logical.nodes[current.left_id]
        require(isinstance(current, ScanNode), "invalid_plan", "聚合缺少事实来源。")
        result.append(Branch(current, tuple(reversed(joins)), population, node))
    return result


def _population(graph, fact, request):
    predicates = [p for p in (graph.evaluation_scope.population, fact.population, request.scope_filters) if p]
    if not predicates:
        return None
    if len(predicates) == 1:
        return predicates[0]
    return PredicateExpr(op="all", children=predicates)


def _validate_request(graph, request):
    require(not graph.scalar_only, "workflow_required", "纯标量发布需由固定工作流执行。")
    require(not graph.rule_layers, "rule_layers", "执行前须将覆盖规则解析为确定的总体和操作数条件。")
    require(not any(f.op == "metric_ref" for f in graph.formulas.values()),
            "metric_ref", "跨指标引用须先解析固定版本。")
    require(request.purpose in graph.binding.uses and
            (graph.lifecycle == "published" or request.purpose == "explore"),
            "use_denied", "未批准该用途，草稿只能探索。", status=403)
    require(len(set(request.groups)) == len(request.groups) and
            set(request.groups) <= graph.glossary.terms.keys(), "unknown_role", "分组字段未登记或重复。")
    require(not request.display or all(f.dimension in request.groups for f in request.display.filters),
            "display_role", "展示条件必须使用已分组的维度。")
    if request.scope_filters:
        for leaf in request.scope_filters.leaves():
            require(leaf.term_id in graph.glossary.terms, "unknown_term", "查询条件引用了未登记的字段。")
            try:
                _validate_literal_domain(leaf, graph.glossary.terms[leaf.term_id])
            except ValueError:
                raise Refusal("predicate_type", "查询条件与业务字段类型不一致。") from None
    if request.as_of:
        require(request.as_of.utcoffset() is not None and all(b.known_at_column for b in graph.binding.facts.values()),
                "unsupported_as_of", "知识时点须带偏移且每个事实均有知识时点列。")


def build_logical_plan(graph: DefinitionGraph, request: ExecutionRequestV2, *,
                       release_fingerprint: str | None = None, side: Side = "target") -> LogicalPlan:
    _validate_request(graph, request)
    period = request.reference_period if side == "reference" else request.period
    require(period, "missing_period", "缺少参照期间。")
    resolve(period, graph.binding.calendar)
    target = request.requested_assurance
    if graph.lifecycle == "published":
        target = max(target, graph.assurance.minimum_publish_level)
    # The frozen roster contract has one column per business key. An increment
    # has a further revision coordinate that such a roster cannot attest.
    roster_facts = {r.fact_id for r in graph.assurance.effective_rosters()}
    for fid, fact in graph.facts.items():
        if fact.revision_mode == "increments":
            require(target != "L3" and fid not in roster_facts, "roster_grain",
                    "增量事实必须同时核对修订序列，单粒度清单不能证明 L3。")

    nodes: dict[str, LogicalNode] = {}

    def add(node: LogicalNode) -> str:
        nodes[node.node_id] = node
        return node.node_id

    aggregates = []
    for index, (fid, fact) in enumerate(graph.facts.items()):
        binding = graph.binding.facts[fid]
        require(binding.term_columns.get(fact.day_term) == binding.day_column and
                set(fact.grain_terms) <= binding.term_columns.keys(),
                "fact_identity", "日期和粒度键必须直接绑定事实表。")
        population = _population(graph, fact, request)
        terms = {fact.day_term, *fact.grain_terms, *request.groups}
        if population:
            terms.update(population.referenced_terms())
        accumulators = []
        for oid, op in graph.operands.items():
            if op.fact_id != fid:
                continue
            if op.measure_term:
                terms.add(op.measure_term)
            if op.where:
                terms.update(op.where.referenced_terms())
            accumulators.append(AggregateAccumulator(operand_id=oid, op=op.op, measure_term=op.measure_term,
                                                     filter_expr=op.where))
        require(accumulators, "unused_fact", "事实未参与任何计算。")
        # LogicalPlan has no purpose field. Qualify the scan ID so a serialized
        # plan keeps its authorized purpose through compile -> execute, too.
        scan_id = f"scan_{index}" if request.purpose == "explore" else f"scan_{index}.{request.purpose}"
        current = add(ScanNode(node_id=scan_id, fact_id=fid, source_id=binding.source_id,
                               table=binding.table, snapshot_id=binding.snapshot_id, period=period,
                               as_of=request.as_of, projected_terms=sorted(terms & binding.term_columns.keys())))
        bound = set(binding.term_columns)
        for edge in graph.binding.relations.values():
            used = terms & edge.exposed_terms.keys()
            if edge.from_fact != fid or not used:
                continue
            require(not used & bound, "ambiguous_term", "同一业务字段存在多个物理来源。")
            require(edge.cardinality in {"N:1", "1:1"} and edge.temporal_mode == "static" and
                    edge.to_source_id == binding.source_id, "unsafe_join", "只接受同源、静态且无扇出的实体关联。")
            current = add(JoinNode(node_id=f"join_{len(nodes)}", left_id=current, edge_id=edge.edge_id))
            bound.update(used)
        require(terms <= bound, "unbound_term", "查询字段无法映射到全部事实。")
        if population:
            current = add(FilterNode(node_id=f"population_{index}", input_id=current,
                                     stage="population", predicate=population))
        aggregates.append(add(AggregateNode(node_id=f"aggregate_{index}", input_id=current,
                                            group_terms=request.groups, accumulators=accumulators,
                                            retain_parent_total=True)))
    if len(aggregates) > 1:
        aggregates = [add(AlignNode(node_id="align", input_ids=aggregates, align_terms=request.groups))]
    current = add(FormulaEvalNode(node_id="formula", input_ids=aggregates, output_node=graph.output))
    current = add(AssuranceCheckNode(node_id="assurance", input_id=current, target_level=target,
                                     allow_empty_days=graph.assurance.allow_empty_days))
    if request.display:
        current = add(DisplayProjectNode(node_id="display", input_id=current, display=request.display))
    return LogicalPlan(release_id=request.release_id, release_fingerprint=release_fingerprint or digest(graph.wire()),
                       side=side, nodes=nodes, root_id=current, assurance_target=target)


def verify_logical_plan(graph: DefinitionGraph, logical: LogicalPlan) -> ExecutionRequestV2:
    """Re-lower the dispatch. A valid DAG alone does not prove that P, U/Q or bindings survived."""
    paths = branches(logical)
    require(paths, "invalid_plan", "缺少可执行的事实分支。")
    first = paths[0]
    fact = graph.facts.get(first.scan.fact_id)
    require(fact, "invalid_plan", "计划引用了未知事实。")
    fixed = [p for p in (graph.evaluation_scope.population, fact.population) if p]
    predicate = first.population.predicate if first.population else None
    scope = None
    if not fixed:
        scope = predicate
    elif predicate and predicate.op == "all" and predicate.children[:-1] == fixed:
        scope = predicate.children[-1]
    root = logical.nodes[logical.root_id]
    purpose = first.scan.node_id.partition(".")[2] or "explore"
    require(purpose in graph.binding.uses, "use_denied", "计划用途未获批准。")
    request = ExecutionRequestV2(release_id=logical.release_id, period=first.scan.period,
                                 reference_period=first.scan.period, as_of=first.scan.as_of,
                                 groups=first.aggregate.group_terms, scope_filters=scope,
                                 display=root.display if isinstance(root, DisplayProjectNode) else None,
                                 purpose=purpose,
                                 requested_assurance=logical.assurance_target)
    require(logical == build_logical_plan(graph, request, side=logical.side,
                                          release_fingerprint=logical.release_fingerprint),
            "invalid_plan", "逻辑计划与当前发布定义不一致。")
    return request
