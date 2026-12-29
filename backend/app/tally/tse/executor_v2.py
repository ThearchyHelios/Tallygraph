"""Transaction-bound TSE 2.0 dispatch, SQL decoding and exact reference evaluation."""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction
from typing import Any, Mapping

from sqlalchemy.exc import SQLAlchemyError

from app.data import engine, rls, table_versions, tally_readonly as ro
from app.data.guard import SqlRejected
from app.db.models import DataSource

from ..contracts import Refusal, digest, number, require
from ..tsm.identity import execution_coordinates
from ..v2_contracts import (
    DefinitionGraph, DisplayProjectNode, ExecutionRequestV2, ExecutionResultV2, PhysicalPlan, RuleCompiler,
)
from . import aggregate, database, facts, reader, rollup
from .assurance import check_assurance, join_proof, proof_material, with_lookup_proofs
from .planner_v2 import Side, build_logical_plan, lookup_columns
from .planning import v2_source_requirements
from .projection import check_source
from .pushdown import compile_physical_plan, lower_verified_plan, verified_physical_plan
from .request import predicate_v2


async def _prepare(builder, dispatch):
    binding, branch = builder.binding, builder.branch
    batch = dispatch.batches[binding.source_id]
    required = {binding.term_columns[t] for t in branch.scan.projected_terms}
    required.update(builder.lookup_keys)
    required.update(c for c in (binding.known_at_column, binding.revision_column, binding.cancelled_column) if c)
    for _, edge in builder.edges:
        required.update(a for a, _ in edge.join_keys)
    effective = builder.fact.revision_mode == "effective_view"
    types = await database.verify_table(batch, binding.table, required, declared=binding.physical_types,
                                        numeric=builder.graph.numeric, allow_views=binding.allow_views or effective,
                                        require_view=effective)
    database.validate_fact_types(builder, types)
    # Retain only types actually read by this plan. Replay never needs a
    # source's unprojected schema or a connection to its catalogue.
    builder.control_types = {c: types[c] for c in sorted(required)}
    require(builder.fact.revision_mode != "latest" or "tg_revision_rank" not in {n.lower() for n in types},
            "revision_conflict", "来源字段与修订标记冲突。")
    for join in branch.joins:
        edge = builder.graph.binding.relations[join.edge_id]
        columns = set(lookup_columns(edge, builder.detail_terms()))
        dimension = dispatch.batches[edge.to_source_id]
        joined = await database.verify_table(dimension, edge.to_table, columns, declared=edge.physical_types,
                                             numeric=builder.graph.numeric, allow_views=binding.allow_views)
        builder.lookup_types[edge.edge_id] = {c: joined[c] for c in sorted(columns)}
        database.validate_relation_types(builder, edge, joined, ro.dialect(dimension.source))


def _empty(branch):
    require(all(op.op in {"sum", "count", "distinct"} for op in branch.aggregate.accumulators),
            "empty_state", "无可用的聚合状态。")
    return 0, {op.operand_id: Fraction() for op in branch.aggregate.accumulators}


def _group_key(graph, fid, terms, raw):
    # SQL NULL remains unknown for predicates. Give an unassigned relation
    # member its own conserved partition only at grouping time.
    direct = graph.binding.facts[fid].term_columns
    return facts.group_key([facts.UNKNOWN_MEMBER if v is None and term not in direct else v
                            for term, v in zip(terms, raw, strict=True)])


def _native_key(graph, fid, terms, raw):
    values = []
    for term, cell in zip(terms, raw, strict=True):
        kind = graph.glossary.terms[term].value_kind
        value = cell.decode("utf-8") if isinstance(cell, bytes) else cell
        require(value != facts.UNKNOWN_MEMBER, "reserved_member", "来源成员与缺失成员保留值冲突。")
        if value is not None:
            if kind == "number":
                value = number(value)
            elif kind == "boolean":
                value = facts.boolean_value(value)
        values.append(value)
    return _group_key(graph, fid, terms, values)


async def _pushed(graph, branch, cursor, dialect, reductions):
    node, cells = branch.aggregate, {}
    groups = node.group_terms
    width = 1 + len(groups) if groups else 0
    scale = 10 ** (graph.numeric.decimal_scale or 0) if dialect == "sqlite" else 1
    async for row in cursor:
        require(len(row) == width + 1 + 4 * len(node.accumulators), "invalid_shape", "聚合列数不符。")
        require(not groups or row[0] in (0, 1), "invalid_shape", "分区标记无效。")
        key = _native_key(graph, branch.scan.fact_id, groups, row[1:width]) if groups and row[0] else None
        require(key not in cells, "partition_gap", "重复分区。")
        values = {}
        for i, spec in enumerate(node.accumulators):
            offset = width + 1 + 4 * i
            value, qualified, valid, invalid = row[offset:offset+4]
            require(type(value) is not float, "binary_precision", "数据库返回了非精确聚合值。")
            if value is not None and spec.op not in {"count", "distinct"}:
                value = number(value) / scale
            op = graph.operands[spec.operand_id]
            values[spec.operand_id] = aggregate.finish_operand(op, value, int(qualified), int(valid), int(invalid))
            if spec.operand_id in reductions:
                reductions[spec.operand_id][key] = {"qualified": int(qualified), "valid": int(valid)}
        cells[key] = int(row[width]), values
        require(len(cells) <= graph.policy.max_groups + 1, "too_many_groups", "超过分组上限。")
    if not cells:
        cells[None] = _empty(branch)
        for oid in cells[None][1]:
            if oid in reductions:
                reductions[oid][None] = {"qualified": 0, "valid": 0}
    require(None in cells, "partition_gap", "缺少独立父量。")
    return cells


def _filter(predicate, schedule, glossary):
    """Bind each slice once. Normalized business days are canonical ISO dates."""
    base = predicate_v2(predicate, glossary)
    if schedule is None:
        return base
    starts = [s.period.start.isoformat() for s in schedule.slices]
    tests = [predicate_v2(s.effective_predicate, glossary) for s in schedule.slices]
    end = schedule.period.end.isoformat()

    def matches(row):
        day = row[schedule.day_term]
        if day is None or not starts[0] <= day < end:
            return False
        return base(row) and tests[bisect_right(starts, day) - 1](row)

    return matches


async def _reference(graph, builder, cursor, lookups, reductions):
    branch = builder.branch
    groups = branch.aggregate.group_terms
    terms = [(t, graph.glossary.terms[t].value_kind) for t in builder.scan_terms()]
    needed = set(builder.detail_terms())
    joined = [(lookup, [(t, col, graph.glossary.terms[t].value_kind)
                        for t, col in sorted(lookup.edge.exposed_terms.items()) if t in needed])
              for lookup in lookups]
    population = _filter(branch.population.predicate if branch.population else None,
                         branch.population.rule_schedule if branch.population else None, graph.glossary)
    operands = [graph.operands[a.operand_id] for a in branch.aggregate.accumulators]
    conditions = [(op, _filter(acc.filter_expr, acc.rule_schedule, graph.glossary))
                  for op, acc in zip(operands, branch.aggregate.accumulators, strict=True)]
    counts, states = {}, {}

    def create_cell(key):
        counts[key] = 0
        states[key] = {op.operand_id: aggregate.ReferenceState(op) for op in operands}
        require(len(states) <= graph.policy.max_groups + 1, "too_many_groups", "超过分组上限。")

    create_cell(None)
    async for values in cursor:
        # COUNT(*) alone projects a constant. Local joins append their key
        # columns after the fact values with a fixed, verified width.
        require(len(values) == (len(terms) + len(builder.lookup_keys) or 1), "invalid_shape", "事实投影列数不符。")
        row = {t: facts.normalized_value(raw, kind, graph.numeric)
               for (t, kind), raw in zip(terms, values, strict=False)}
        if joined:
            keys = dict(zip(builder.lookup_keys, values[len(terms):], strict=True))
            for lookup, fields in joined:
                match = lookup.match(keys, row[builder.fact.day_term])
                for term, column, kind in fields:
                    if match is not None:
                        row[term] = facts.normalized_value(match[column], kind, graph.numeric)
                    elif lookup.edge.unmatched_policy == "unknown_member" and kind in {"text", "identity", "code"}:
                        row[term] = facts.UNKNOWN_MEMBER
                    else:
                        row[term] = None
        if not population(row):
            continue
        counts[None] += 1
        if groups:
            key = _group_key(graph, builder.fact.fact_id, groups, [row[t] for t in groups])
            if key not in states:
                create_cell(key)
            counts[key] += 1
        for op, matches in conditions:
            if matches(row):
                value = row[op.measure_term] if op.measure_term else 1
                day = row.get(builder.fact.day_term)
                states[None][op.operand_id].add(value, day)
                if groups:
                    states[key][op.operand_id].add(value, day)
    cells = {}
    for key, part in states.items():
        values = {}
        for oid, state in part.items():
            values[oid] = state.finish()
            if oid in reductions:
                detail = {"qualified": state.qualified, "valid": state.valid}
                if state.last is not None:
                    # The scan normalizes the business day to a canonical ISO date.
                    detail["at"] = state.last
                reductions[oid][key] = detail
        cells[key] = counts[key], values
    return cells


@dataclass(frozen=True)
class _Snapshot:
    batches: dict[str, ro.ReadBatch]
    knowledge_cutoff: datetime
    budget: reader.RowBudget


class PlanExecutor:
    """Bind a trusted server-resolved source vector and authenticated principal."""

    build_logical_plan = staticmethod(build_logical_plan)
    compile_physical_plan = staticmethod(compile_physical_plan)

    def __init__(self, sources: Mapping[str, Any], *, principal, actor_domain=None,
                 timeout_s: int = 60, query_budget: int = 16, meter: reader.Meter | None = None,
                 rule_compiler: RuleCompiler | None = None, row_budget: int | None = None):
        self.sources = dict(sources)
        self.principal = principal
        self.meter = meter
        self.row_budget = row_budget
        self._shared: _Snapshot | None = None
        self.rule_compiler = rule_compiler
        self.timeout_s, self.query_budget = timeout_s, query_budget
        self.source_pins, self._identity = self._resolve()
        self.actor_domain = actor_domain or self._identity

    def _resolve(self):
        pins, domains = {}, {}
        for sid, source in self.sources.items():
            require(source.id == sid, "source_changed", "数据来源与授权不一致。")
            check_source(source, self.principal)
            # A subset can neither establish global uniqueness nor independent coverage.
            require(not rls.has_rls_policies(source), "revision_visibility",
                    "行权限下无法证明完整总体，请使用在来源端获批的生效视图。", status=403)
            if source.origin == "upload":
                require(getattr(source, "snapshot_id", None) and source.immutable and source.expected_sha256,
                        "snapshot_expired", "上传来源必须先解析至固定版本。")
                pins[sid] = source.snapshot_id
            else:
                if source.kind in ro.LOCAL:
                    require(not table_versions.under_uploads(source.database)
                            and not table_versions.reaches_app_files(source.database),
                            "source_permission", "手工连接不能指向受管版本或应用库。", status=403)
                pins[sid] = reader.source_identity(source)
            domains[sid] = [reader.domain(source, self.principal), getattr(source, "expected_sha256", None)]
        actor = [getattr(self.principal, name, None) for name in ("user_id", "username", "role")]
        return pins, digest([domains, actor, sorted(getattr(self.principal, "groups", ()) or ())])

    @classmethod
    async def from_session(cls, session, principal, graph, *, source_pins=None, **options):
        sources = {}
        for sid, fixed in v2_source_requirements(graph).items():
            current = await session.get(DataSource, sid, populate_existing=True)
            require(current, "source_unavailable", "来源不可用。")
            requested = (source_pins or {}).get(sid)
            require(not fixed or not requested or requested == fixed, "snapshot_changed", "固定快照已变化。")
            try:
                sources[sid] = await table_versions.resolve_source(session, current, fixed or requested)
            except table_versions.SnapshotMissing:
                raise Refusal("snapshot_expired", "所需来源版本已失效。") from None
        result = cls(sources, principal=principal, **options)
        require(source_pins is None or result.source_pins == source_pins, "source_changed", "来源向量已发生变化。")
        return result

    def for_graph(self, graph, *, query_budget=None, snapshot=None):
        """Restrict a composite executor to one local plan without changing the actor domain."""
        require(self._resolve() == (self.source_pins, self._identity), "source_changed", "读取主体或数据源已变化。")
        subset = {sid: self.sources[sid] for sid in v2_source_requirements(graph)}
        scoped = PlanExecutor(subset, principal=self.principal, actor_domain=self.actor_domain,
                              timeout_s=self.timeout_s,
                              query_budget=self.query_budget if query_budget is None else query_budget,
                              meter=self.meter, rule_compiler=self.rule_compiler, row_budget=self.row_budget)
        require(all(pin == self.source_pins[sid] for sid, pin in scoped.source_pins.items()),
                "source_changed", "复合指标的共享来源已变化。")
        scoped._shared = snapshot
        return scoped

    @asynccontextmanager
    async def snapshot(self, requirements, timeout_s):
        """All plans sharing a live source read the very same transaction and knowledge cut."""
        require(self._resolve() == (self.source_pins, self._identity), "source_changed", "读取主体或数据源已变化。")
        if self._shared is not None:
            require(all(self._shared.batches[sid].source is self.sources[sid] for sid in requirements),
                    "source_changed", "复合指标的读取事务与授权来源不一致。")
            yield self._shared
            return
        try:
            async with asyncio.timeout(timeout_s), AsyncExitStack() as stack:
                batches = {}
                for sid in requirements:
                    batches[sid] = await stack.enter_async_context(ro.batch(self.sources[sid], timeout_s))
                yield _Snapshot(batches, datetime.now(UTC), reader.RowBudget(self.row_budget))
        except TimeoutError:
            raise Refusal("read_timeout", "只读查询超时，未使用部分结果。") from None
        except engine.SnapshotTampered:
            raise Refusal("snapshot_changed", "快照完整性核验失败。") from None
        except (SQLAlchemyError, ro.ReadUnavailable, SqlRejected, OSError, ValueError, OverflowError):
            raise Refusal("read_unavailable", "未能完成只读事务或精确计算。") from None

    def _dialect(self, graph):
        require(self.sources.keys() == v2_source_requirements(graph).keys(), "source_changed", "计划来源与授权不一致。")
        dialects = {ro.dialect(self.sources[graph.binding.facts[f].source_id]) for f in graph.facts}
        require(len(dialects) == 1, "mixed_dialects", "多个事实须使用同一 SQL 方言。")
        return dialects.pop()

    def _source_dialects(self):
        return {sid: ro.dialect(source) for sid, source in self.sources.items()}

    def preview(self, graph: DefinitionGraph, request: ExecutionRequestV2, *, release_fingerprint=None,
                side: Side = "target", force_reference_engine=False) -> PhysicalPlan:
        """Compile both stages without opening any business connection."""
        logical = build_logical_plan(graph, request, release_fingerprint=release_fingerprint, side=side,
                                     rule_compiler=self.rule_compiler)
        return compile_physical_plan(graph, logical, dialect=self._dialect(graph), source_pins=self.source_pins,
                                     actor_domain=self.actor_domain, force_reference_engine=force_reference_engine,
                                     source_dialects=self._source_dialects(), rule_compiler=self.rule_compiler)

    async def run(self, graph: DefinitionGraph, request: ExecutionRequestV2, *, release_fingerprint=None,
                  side: Side = "target", force_reference_engine=False) -> ExecutionResultV2:
        plan = self.preview(graph, request, release_fingerprint=release_fingerprint, side=side,
                            force_reference_engine=force_reference_engine)
        return await self._execute(graph, plan, min(self.timeout_s, request.timeout_s),
                                   min(self.query_budget, request.query_budget))

    async def execute(self, graph: DefinitionGraph, physical: PhysicalPlan) -> ExecutionResultV2:
        return await self._execute(graph, physical, self.timeout_s, self.query_budget)

    async def _execute(self, graph, physical, timeout_s, query_budget):
        # Never run a statement supplied by a caller, even with a self-consistent digest.
        plan, request, schedules, builders = verified_physical_plan(
            graph, physical.logical, self._dialect(graph), self.source_pins, self.actor_domain,
            physical.decision.engine == "python_exact_ref", self.rule_compiler, self._source_dialects())
        require(plan == physical, "projection_changed", "派发计划或参数已发生变化。")
        coordinates = execution_coordinates(graph, request, plan.logical.side)
        failures, bounds = {}, {}
        requirements = v2_source_requirements(graph)
        async with self.snapshot(requirements, timeout_s) as snapshot:
            batches = {sid: snapshot.batches[sid] for sid in requirements}
            for sid, batch in batches.items():
                if ro.dialect(batch.source) == "sqlite":
                    bounds[sid] = database.SQLiteNumericRange()
                    failures[sid] = await database.register_v2_functions(batch, graph, bounds=bounds[sid])
            dispatch = reader.V2Dispatch(batches, query_budget, failures, meter=self.meter,
                                         row_budget=snapshot.budget, knowledge_cutoff=snapshot.knowledge_cutoff)
            for builder in builders:
                await _prepare(builder, dispatch)
            if any(b.verified_types or b.branch.joins or b.binding.cancelled_column or b.branch.scan.as_of
                   for b in builders):
                # Metadata can reveal previously undeclared decimal text or
                # MONEY. Recompile before any business read on this snapshot.
                plan = lower_verified_plan(graph, plan.logical, builders, self.source_pins, self.actor_domain,
                                           plan.decision.engine == "python_exact_ref",
                                           source_dialects=self._source_dialects())
            assurance = await check_assurance(graph, plan, dispatch, builders=[b.fork() for b in builders],
                                               schedules=schedules)
            if plan.decision.dialect == "sqlite" and plan.decision.engine == "sql_pushdown":
                for builder in builders:
                    fid = builder.fact.fact_id
                    bound = bounds[builder.binding.source_id]
                    if bound.needs_stream(dispatch.raw_counts[fid]):
                        builder.sqlite_range_guard = True
                        dispatch.proof_inputs[fid]["sqlite_scaled_bits"] = bound.bits
                if any(b.sqlite_range_guard for b in builders):
                    plan = lower_verified_plan(graph, plan.logical, builders, self.source_pins, self.actor_domain,
                                               False, source_dialects=self._source_dialects())
            reduced, local = {}, {}
            reductions = {oid: {} for oid, op in graph.operands.items() if op.op not in {"sum", "count"}}
            statements = {nid: stmt for stmt in plan.statements for nid in stmt.node_ids}
            for builder in builders:
                scan, fid = builder.branch.scan, builder.fact.fact_id
                dispatch.fact_id = fid
                statement = statements[scan.node_id]
                lookups = []
                for node in builder.branch.lookups:
                    lookup = facts.TemporalLookup(graph, node, scan.period, builder.lookup_types[node.edge_id],
                                                  statements[node.node_id].dialect)
                    async with dispatch.stream(statements[node.node_id]) as cursor:
                        await lookup.load(cursor)
                    lookups.append(lookup)
                async with dispatch.stream(statement) as cursor:
                    if plan.decision.engine == "sql_pushdown":
                        result = await _pushed(graph, builder.branch, cursor, plan.decision.dialect, reductions)
                    else:
                        result = await _reference(graph, builder, cursor, lookups, reductions)
                reduced[fid] = result
                if lookups:
                    local[fid] = [join_proof(
                        lookup.edge, scan, plan.source_pins,
                        [statement.statement_digest, statements[lookup.node.node_id].statement_digest],
                        dispatch.raw_counts[fid], lookup.rows, lookup.unmatched) for lookup in lookups]
            assurance = with_lookup_proofs(assurance, local)
        groups = builders[0].branch.aggregate.group_terms
        states = rollup.reduction_states(graph, reduced, reductions)
        proofs = proof_material(assurance, schedules, dispatch.reads)
        total, operands, rows, supports = rollup.align_v2(graph, reduced, groups, dispatch.raw_counts,
                                                         reduction_states=states, period=builders[0].branch.scan.period,
                                                         rule_schedules=proofs["rule_schedules"])
        root = plan.logical.nodes[plan.logical.root_id]
        shown, hidden = rollup.display_v2(graph, rows, root.display if isinstance(root, DisplayProjectNode) else None)
        replay = {**coordinates, "source_pins": plan.source_pins, "actor_domain": plan.actor_domain,
                  "decision": plan.decision.wire(), "release_fingerprint": plan.logical.release_fingerprint,
                  "parent_support": supports, "raw_counts": dispatch.raw_counts,
                  "proof_inputs": dispatch.proof_inputs, "source_dialects": self._source_dialects(),
                  "queries": dispatch.reads, "partition_digest": digest(rows),
                  "reduction_version": rollup.REDUCTION_VERSION,
                  "parent_digest": digest([total, operands, shown, hidden]), **proofs,
                  "aggregate_rows": sum(len(cells) for cells in reduced.values())}
        if states:
            replay["reduction_states"] = states
        replay["proof_digest"] = digest([plan.plan_id, replay, assurance.wire()])
        return ExecutionResultV2(plan_id=plan.plan_id, parent_total=total, parent_operands=operands,
                                 full_partitions=rows, displayed_rows=shown, hidden_net=hidden,
                                 assurance=assurance, replay_material=replay)


async def execute_request(session, principal, graph: DefinitionGraph, request: ExecutionRequestV2, *,
                          release_fingerprint=None, side: Side = "target", force_reference_engine=False,
                          source_pins=None, meter: reader.Meter | None = None,
                          query_budget: int | None = None) -> ExecutionResultV2:
    """Host entry point after source authorization. Resolve snapshots without changing the active pointer."""
    executor = await PlanExecutor.from_session(session, principal, graph, source_pins=source_pins, meter=meter,
                                               query_budget=request.query_budget if query_budget is None else query_budget,
                                               timeout_s=request.timeout_s)
    return await executor.run(graph, request, release_fingerprint=release_fingerprint, side=side,
                              force_reference_engine=force_reference_engine)
