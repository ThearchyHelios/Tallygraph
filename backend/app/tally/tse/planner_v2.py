"""Lower a released graph to fact-local branches and a shared semantic tail."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from ..contracts import Refusal, digest, require
from ..v2_contracts import (
    AggregateAccumulator, AggregateNode, AlignNode, AssuranceCheckNode, CompiledRuleSchedule, DefinitionGraph,
    DisplayProjectNode, ExecutionRequestV2, FilterNode, FormulaEvalNode, JoinNode,
    LogicalNode, LogicalPlan, LookupNode, PredicateExpr, RuleCompiler, ScanNode,
)
from .calendar import resolve
from .request import validate_predicate

Side = Literal["target", "reference", "trial"]


@dataclass(frozen=True)
class Branch:
    scan: ScanNode
    joins: tuple[JoinNode, ...]
    population: FilterNode | None
    aggregate: AggregateNode
    lookups: tuple[LookupNode, ...]

    @property
    def nodes(self) -> list[str]:
        return [self.scan.node_id, *(l.node_id for l in self.lookups), *(j.node_id for j in self.joins),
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
        joins.reverse()
        lookups = tuple(logical.nodes[j.right_id] for j in joins if j.right_id)
        result.append(Branch(current, tuple(joins), population, node, lookups))
    return sorted(result, key=lambda branch: branch.scan.fact_id)


def _conjunction(*conditions):
    predicates = [p for p in conditions if p]
    if not predicates:
        return None
    if len(predicates) == 1:
        return predicates[0]
    try:
        return PredicateExpr(op="all", children=predicates)
    except ValidationError:
        raise Refusal("predicate_budget", "合并后的规则条件超过谓词预算。") from None


def _schedules(graph, period, compiler):
    schedules: dict[str, dict[str, CompiledRuleSchedule]] = {fid: {} for fid in sorted(graph.facts)}
    if not graph.rule_layers:
        return schedules
    if compiler is None:
        try:
            from ..tsm.rules import DefaultRuleCompiler
        except ModuleNotFoundError as exc:
            if exc.name != f"{__package__.rsplit('.', 1)[0]}.tsm.rules":
                raise
            raise Refusal("rule_compiler_unavailable", "尚未安装规则编译器。") from None
        compiler = DefaultRuleCompiler()
    for scope in sorted({layer.target_scope for layer in graph.rule_layers}):
        targets = sorted(graph.facts) if scope == "population" else [graph.operands[scope].fact_id]
        layers = [layer for layer in graph.rule_layers if layer.target_scope == scope]
        for fid in targets:
            result = compiler.compile_schedule(graph, period, fact_id=fid, target_scope=scope)
            require(isinstance(result, CompiledRuleSchedule), "invalid_schedule", "缺少类型化规则计划。")
            try:
                schedule = CompiledRuleSchedule.model_validate(result.wire())
            except ValidationError:
                raise Refusal("invalid_schedule", "规则时间切片无效。") from None
            require(schedule.fact_id == fid and schedule.day_term == graph.facts[fid].day_term
                    and schedule.period == period and schedule.target_scope == scope,
                    "invalid_schedule", "规则时间切片与事实、期间或作用域不一致。")
            for window in schedule.slices:
                validate_predicate(window.effective_predicate, graph.glossary)
                start, end = window.period.start, window.period.end
                active = set()
                for layer in layers:
                    effective = layer.effective
                    if effective and (effective.end <= start or end <= effective.start):
                        continue
                    require(not effective or effective.start <= start and end <= effective.end,
                            "invalid_schedule", "时间切片跨越规则生效边界。")
                    active.add(layer.layer_id)
                require(set(window.active_layer_ids + window.overridden_layer_ids) == active,
                        "invalid_schedule", "规则层标识与切片生效期间不符。")
            validate_predicate(schedule.lowered_predicate, graph.glossary)
            schedules[fid][scope] = schedule
    return schedules


def _fixed_population(graph, fact):
    return [p for p in (graph.evaluation_scope.population, fact.population) if p]


def _compose_filter(schedule, *fixed, scope=None):
    # Preserve the sealed order (fixed, rule, caller) whenever it fits.
    if schedule and schedule.lowered_mode == "single_predicate":
        try:
            return _conjunction(*fixed, schedule.lowered_predicate, scope), None
        except Refusal as exc:
            if exc.code != "predicate_budget":
                raise
    # Only the schedule has a separate slot. The other filters must still
    # fit in one bounded predicate, including when the schedule is piecewise.
    return _conjunction(*fixed, scope), schedule


def filter_terms(predicate, schedule):
    """A slice can be the only consumer of a day, measure or joined role."""
    terms = predicate.referenced_terms() if predicate else set()
    if schedule:
        terms.add(schedule.day_term)
        for window in schedule.slices:
            if window.effective_predicate:
                terms.update(window.effective_predicate.referenced_terms())
    return terms


def schedule_digests(schedules):
    return {scope: digest(schedule.wire()) for scope, schedule in schedules.items()}


def lookup_columns(edge, terms):
    columns = {right for _, right in edge.join_keys}
    columns.update(edge.exposed_terms[t] for t in terms if t in edge.exposed_terms)
    columns.update(c for c in (edge.valid_from_col, edge.valid_to_col, edge.known_at_col,
                               edge.revision_col, edge.cancelled_col) if c)
    require(len(columns) <= 64, "projection_budget", "关联投影超过列数上限。")
    return sorted(columns)


def validate_grain(fact, binding):
    require(binding.term_columns.get(fact.day_term) == binding.day_column and
            set(fact.grain_terms) <= binding.term_columns.keys(),
            "fact_identity", "日期和粒度键必须直接绑定事实表。")
    if fact.moved_day_policy == "reject_moved_day":
        require(all(binding.term_columns[t].casefold() != binding.day_column.casefold() for t in fact.grain_terms),
                "moved_day_revision", "跨日修订的实体键不得包含业务日列或其别名。")


def _validate_request(graph, request):
    require(not graph.scalar_only, "workflow_required", "纯标量发布需由固定工作流执行。")
    require(not any(f.op == "metric_ref" for f in graph.formulas.values()),
            "metric_ref", "跨指标引用须先解析固定版本。")
    require(request.purpose in graph.binding.uses and
            (graph.lifecycle == "published" or request.purpose == "explore"),
            "use_denied", "未批准该用途，草稿只能探索。", status=403)
    require(len(set(request.groups)) == len(request.groups) and
            set(request.groups) <= graph.glossary.terms.keys(), "unknown_role", "分组字段未登记或重复。")
    require(not request.display or all(f.dimension in request.groups for f in request.display.filters),
            "display_role", "展示条件必须使用已分组的维度。")
    validate_predicate(request.scope_filters, graph.glossary)
    validate_predicate(graph.evaluation_scope.population, graph.glossary)
    for fid in sorted(graph.facts):
        validate_predicate(graph.facts[fid].population, graph.glossary)
    for oid in sorted(graph.operands):
        op = graph.operands[oid]
        validate_predicate(op.where, graph.glossary)
        if op.measure_term and graph.glossary.terms[op.measure_term].value_kind != "number":
            require(op.domain == "signed" and op.op in {"count", "distinct"},
                    "value_domain", "数值比较及适用域检查必须绑定数值字段。")
    for layer in graph.rule_layers:
        validate_predicate(layer.applies_to, graph.glossary)
        validate_predicate(layer.predicate, graph.glossary)
    if request.as_of:
        require(request.as_of.utcoffset() is not None and all(b.known_at_column for b in graph.binding.facts.values()),
                "unsupported_as_of", "知识时点须带偏移且每个事实均有知识时点列。")


def build_logical_plan(graph: DefinitionGraph, request: ExecutionRequestV2, *,
                       release_fingerprint: str | None = None, side: Side = "target",
                       rule_compiler: RuleCompiler | None = None) -> LogicalPlan:
    return lower_dispatch(graph, request, release_fingerprint, side, rule_compiler)[0]


def lower_dispatch(graph, request, release_fingerprint, side, rule_compiler):
    _validate_request(graph, request)
    period = request.reference_period if side == "reference" else request.period
    require(period, "missing_period", "缺少参照期间。")
    schedules = _schedules(graph, period, rule_compiler)
    return _lower(graph, request, period, schedules, release_fingerprint, side), schedules


def _lower(graph, request, period, schedules, release_fingerprint, side):
    resolve(period, graph.binding.calendar)
    target = request.requested_assurance
    if graph.lifecycle == "published":
        target = max(target, graph.assurance.minimum_publish_level)
    # The frozen roster contract has one column per business key. An increment
    # has a further revision coordinate that such a roster cannot attest.
    roster_facts = {r.fact_id for r in graph.assurance.effective_rosters()}
    for fid, fact in sorted(graph.facts.items()):
        if fact.revision_mode == "increments":
            require(target != "L3" and fid not in roster_facts, "roster_grain",
                    "增量事实必须同时核对修订序列，单粒度清单不能证明 L3。")

    nodes: dict[str, LogicalNode] = {}

    def add(node: LogicalNode) -> str:
        nodes[node.node_id] = node
        return node.node_id

    aggregates = []
    # Formula inputs have a semantic order (e.g. numerator before denominator).
    # Use that traversal for accumulators and stable identifiers for maps.
    operands = [graph.operands[k] for k in graph.topological_order() if k in graph.operands]
    for index, (fid, fact) in enumerate(sorted(graph.facts.items())):
        binding = graph.binding.facts[fid]
        validate_grain(fact, binding)
        rules = schedules[fid]
        population, population_schedule = _compose_filter(
            rules.get("population"), *_fixed_population(graph, fact), scope=request.scope_filters)
        terms = {fact.day_term, *fact.grain_terms, *request.groups}
        terms.update(filter_terms(population, population_schedule))
        accumulators = []
        for op in operands:
            if op.fact_id != fid:
                continue
            oid = op.operand_id
            if op.measure_term:
                terms.add(op.measure_term)
            condition, schedule = _compose_filter(rules.get(oid), op.where)
            terms.update(filter_terms(condition, schedule))
            accumulators.append(AggregateAccumulator(operand_id=oid, op=op.op, measure_term=op.measure_term,
                                                     filter_expr=condition, rule_schedule=schedule))
        require(accumulators, "unused_fact", "事实未参与任何计算。")
        # LogicalPlan has no purpose field. Qualify the scan ID so a serialized
        # plan keeps its authorized purpose through compile -> execute, too.
        scan_id = f"scan_{index}" if request.purpose == "explore" else f"scan_{index}.{request.purpose}"
        current = add(ScanNode(node_id=scan_id, fact_id=fid, source_id=binding.source_id,
                               table=binding.table, snapshot_id=binding.snapshot_id, period=period,
                               as_of=request.as_of, projected_terms=sorted(terms & binding.term_columns.keys())))
        bound = set(binding.term_columns)
        edges = [e for _, e in sorted(graph.binding.relations.items())
                 if e.from_fact == fid and terms & e.exposed_terms.keys()]
        # Once a lookup is local, the entire join chain uses the same per-row
        # proof path. Preserve the single SQL statement for plain static joins.
        local = any(e.to_source_id != binding.source_id or e.temporal_mode != "static"
                    or e.revision_col or e.cancelled_col or e.known_at_col
                    or e.unmatched_policy == "unknown_member" for e in edges)
        for edge in edges:
            used = terms & edge.exposed_terms.keys()
            require(not used & bound, "ambiguous_term", "同一业务字段存在多个物理来源。")
            require(edge.cardinality in {"N:1", "1:1"}, "unsafe_join", "只接受无扇出的实体关联。")
            if edge.temporal_mode == "as_of" or edge.temporal_anchor == "as_of_date":
                require(request.as_of and edge.known_at_col and binding.known_at_column,
                        "unsupported_as_of", "时点关系须指定知识时点及双方的知识时点列。")
            right = None
            if local:
                right = add(LookupNode(node_id=f"lookup_{len(nodes)}", edge_id=edge.edge_id,
                                       source_id=edge.to_source_id, table=edge.to_table,
                                       snapshot_id=edge.snapshot_id, temporal_mode=edge.temporal_mode,
                                       as_of=request.as_of, projected_columns=lookup_columns(edge, used)))
            current = add(JoinNode(node_id=f"join_{len(nodes)}", left_id=current, right_id=right, edge_id=edge.edge_id))
            bound.update(used)
        require(terms <= bound, "unbound_term", "查询字段无法映射到全部事实。")
        if population or population_schedule:
            current = add(FilterNode(node_id=f"population_{index}", input_id=current,
                                     stage="population", predicate=population, rule_schedule=population_schedule))
        aggregate_id = f"aggregate_{index}"
        if rules:
            # Seal both schedule forms and the separate caller scope through the ID.
            scope = request.scope_filters.wire() if request.scope_filters else None
            aggregate_id += "." + digest([schedule_digests(rules), scope])
        aggregates.append(add(AggregateNode(node_id=aggregate_id, input_id=current,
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


def verify_logical_plan(graph: DefinitionGraph, logical: LogicalPlan, *,
                        rule_compiler: RuleCompiler | None = None) -> ExecutionRequestV2:
    return verified_dispatch(graph, logical, rule_compiler)[0]


def verified_dispatch(graph, logical, rule_compiler):
    """Re-lower the dispatch. A valid DAG alone does not prove that P, U/Q or bindings survived."""
    paths = branches(logical)
    require(paths, "invalid_plan", "缺少可执行的事实分支。")
    first = paths[0]
    fact = graph.facts.get(first.scan.fact_id)
    require(fact, "invalid_plan", "计划引用了未知事实。")
    for path in paths:
        for node in (path.population, *path.aggregate.accumulators):
            if node and node.rule_schedule is not None:
                from ..tsm.rules import verify_schedule

                verify_schedule(graph, node.rule_schedule)
    schedules = _schedules(graph, first.scan.period, rule_compiler)
    fixed = _fixed_population(graph, fact)
    schedule = schedules[fact.fact_id].get("population")
    if first.population and first.population.rule_schedule is None and schedule and schedule.lowered_predicate:
        fixed.append(schedule.lowered_predicate)
    predicate = first.population.predicate if first.population else None
    scope = None
    if not fixed:
        scope = predicate
    elif (predicate and predicate.op == "all"
          and [digest(p.wire()) for p in predicate.children[:-1]] == [digest(p.wire()) for p in fixed]):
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
    # Check the sealed caller scope and fixed predicates before interpreting
    # recovered literals. Python model equality equates True with 1 and False with 0.
    rebuilt = _lower(graph, request, first.scan.period, schedules, logical.release_fingerprint, logical.side)
    require(digest(logical.wire()) == digest(rebuilt.wire()),
            "invalid_plan", "逻辑计划与当前发布定义不一致。")
    _validate_request(graph, request)
    return request, schedules
