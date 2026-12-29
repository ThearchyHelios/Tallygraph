"""Transaction-bound TSE 2.0 dispatch, SQL decoding and exact reference evaluation."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from fractions import Fraction
from typing import Any, Mapping

from sqlalchemy.exc import SQLAlchemyError

from app.data import engine, rls, table_versions, tally_readonly as ro
from app.data.guard import SqlRejected
from app.db.models import DataSource

from ..contracts import Refusal, digest, number, require
from ..tsm.identity import execution_coordinates
from ..v2_contracts import (
    DefinitionGraph, DisplayProjectNode, ExecutionRequestV2, ExecutionResultV2, PhysicalPlan,
)
from . import aggregate, database, facts, reader, rollup
from .assurance import check_assurance
from .planner_v2 import Side, branches, build_logical_plan, verify_logical_plan
from .planning import v2_source_requirements
from .projection import check_source
from .pushdown import FactSQL, compile_physical_plan, lower_verified_plan
from .request import predicate_v2


async def _prepare(builder, dispatch):
    binding, branch = builder.binding, builder.branch
    batch = dispatch.batches[binding.source_id]
    required = {binding.term_columns[t] for t in branch.scan.projected_terms}
    required.update(c for c in (binding.known_at_column, binding.revision_column, binding.cancelled_column) if c)
    for _, edge in builder.edges:
        required.update(a for a, _ in edge.join_keys)
    effective = builder.fact.revision_mode == "effective_view"
    types = await database.verify_table(batch, binding.table, required, declared=binding.physical_types,
                                        numeric=builder.graph.numeric, allow_views=binding.allow_views or effective,
                                        require_view=effective)
    database.validate_fact_types(builder, types)
    require(builder.fact.revision_mode != "latest" or "tg_revision_rank" not in {n.lower() for n in types},
            "revision_conflict", "来源字段与修订标记冲突。")
    for _, edge in builder.edges:
        columns = {b for _, b in edge.join_keys} | set(edge.exposed_terms.values())
        joined = await database.verify_table(batch, edge.to_table, columns, numeric=builder.graph.numeric,
                                             allow_views=binding.allow_views)
        selected = {term: edge.exposed_terms[term] for term in builder.detail_terms() if term in edge.exposed_terms}
        database.validate_term_types(builder, joined, selected)


def _empty(branch):
    require(all(op.op in {"sum", "count", "distinct"} for op in branch.aggregate.accumulators),
            "empty_state", "无可用的聚合状态。")
    return 0, {op.operand_id: Fraction() for op in branch.aggregate.accumulators}


def _native_key(graph, terms, raw):
    values = []
    for term, value in zip(terms, raw, strict=True):
        kind = graph.glossary.terms[term].value_kind
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        if value is not None:
            if kind == "number":
                value = number(value)
            elif kind == "boolean":
                value = facts.boolean_value(value)
        values.append(value)
    return facts.group_key(values)


async def _pushed(graph, branch, cursor, dialect):
    node, cells = branch.aggregate, {}
    groups = node.group_terms
    width = 1 + len(groups) if groups else 0
    scale = 10 ** (graph.numeric.decimal_scale or 0) if dialect == "sqlite" else 1
    async for row in cursor:
        require(len(row) == width + 1 + 4 * len(node.accumulators), "invalid_shape", "聚合列数不符。")
        require(not groups or row[0] in (0, 1), "invalid_shape", "分区标记无效。")
        key = _native_key(graph, groups, row[1:width]) if groups and row[0] else None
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
        cells[key] = int(row[width]), values
        require(len(cells) <= graph.policy.max_groups + 1, "too_many_groups", "超过分组上限。")
    if not cells:
        cells[None] = _empty(branch)
    require(None in cells, "partition_gap", "缺少独立父量。")
    return cells


async def _reference(graph, builder, cursor):
    branch = builder.branch
    groups = branch.aggregate.group_terms
    terms = [(t, graph.glossary.terms[t].value_kind) for t in builder.detail_terms()]
    population = predicate_v2(branch.population.predicate if branch.population else None, graph.glossary)
    operands = [graph.operands[a.operand_id] for a in branch.aggregate.accumulators]
    conditions = [(op, predicate_v2(op.where, graph.glossary)) for op in operands]
    counts, states = {}, {}

    def create_cell(key):
        counts[key] = 0
        states[key] = {op.operand_id: aggregate.ReferenceState(op) for op in operands}
        require(len(states) <= graph.policy.max_groups + 1, "too_many_groups", "超过分组上限。")

    create_cell(None)
    async for values in cursor:
        row = {t: facts.normalized_value(raw, kind, graph.numeric) for (t, kind), raw in zip(terms, values)}
        if not population(row):
            continue
        counts[None] += 1
        if groups:
            key = facts.group_key([row[t] for t in groups])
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
    return {key: (counts[key], {oid: state.finish() for oid, state in part.items()})
            for key, part in states.items()}


class PlanExecutor:
    """Bind a trusted server-resolved source vector and authenticated principal."""

    build_logical_plan = staticmethod(build_logical_plan)
    compile_physical_plan = staticmethod(compile_physical_plan)

    def __init__(self, sources: Mapping[str, Any], *, principal, actor_domain=None,
                 timeout_s: int = 60, query_budget: int = 16, meter: reader.Meter | None = None):
        self.sources = dict(sources)
        self.principal = principal
        self.meter = meter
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

    def _dialect(self, graph):
        require(self.sources.keys() == v2_source_requirements(graph).keys(), "source_changed", "计划来源与授权不一致。")
        dialects = {ro.dialect(self.sources[graph.binding.facts[f].source_id]) for f in graph.facts}
        require(len(dialects) == 1, "mixed_dialects", "多个事实须使用同一 SQL 方言。")
        return dialects.pop()

    def preview(self, graph: DefinitionGraph, request: ExecutionRequestV2, *, release_fingerprint=None,
                side: Side = "target", force_reference_engine=False) -> PhysicalPlan:
        """Compile both stages without opening any business connection."""
        logical = build_logical_plan(graph, request, release_fingerprint=release_fingerprint, side=side)
        return compile_physical_plan(graph, logical, dialect=self._dialect(graph), source_pins=self.source_pins,
                                     actor_domain=self.actor_domain, force_reference_engine=force_reference_engine)

    async def run(self, graph: DefinitionGraph, request: ExecutionRequestV2, *, release_fingerprint=None,
                  side: Side = "target", force_reference_engine=False) -> ExecutionResultV2:
        plan = self.preview(graph, request, release_fingerprint=release_fingerprint, side=side,
                            force_reference_engine=force_reference_engine)
        return await self._execute(graph, plan, request, min(self.timeout_s, request.timeout_s),
                                   min(self.query_budget, request.query_budget))

    async def execute(self, graph: DefinitionGraph, physical: PhysicalPlan) -> ExecutionResultV2:
        request = verify_logical_plan(graph, physical.logical)
        return await self._execute(graph, physical, request, self.timeout_s, self.query_budget)

    async def _execute(self, graph, physical, request, timeout_s, query_budget):
        require(self._resolve() == (self.source_pins, self._identity), "source_changed", "读取主体或数据源已变化。")
        # Never run a statement supplied by a caller, even with a self-consistent digest.
        plan = compile_physical_plan(graph, physical.logical, dialect=self._dialect(graph),
                                     source_pins=self.source_pins, actor_domain=self.actor_domain,
                                     force_reference_engine=physical.decision.engine == "python_exact_ref")
        require(plan == physical, "projection_changed", "派发计划或参数已发生变化。")
        coordinates = execution_coordinates(graph, request, plan.logical.side)
        failures = {}
        try:
            async with asyncio.timeout(timeout_s), AsyncExitStack() as stack:
                batches = {}
                for sid, source in self.sources.items():
                    batch = await stack.enter_async_context(ro.batch(source, timeout_s))
                    batches[sid] = batch
                    if ro.dialect(source) == "sqlite":
                        failures[sid] = await database.register_v2_functions(batch, graph)
                dispatch = reader.V2Dispatch(batches, query_budget, failures, meter=self.meter)
                builders = [FactSQL(graph, path, plan.decision.dialect) for path in branches(plan.logical)]
                for builder in builders:
                    await _prepare(builder, dispatch)
                if any(b.verified_types for b in builders):
                    # Metadata can reveal previously undeclared decimal text or
                    # MONEY. Recompile before any business read on this snapshot.
                    plan = lower_verified_plan(graph, plan.logical, builders, self.source_pins, self.actor_domain,
                                               plan.decision.engine == "python_exact_ref")
                assurance = await check_assurance(graph, plan, dispatch, builders=builders)
                reduced = {}
                for builder, statement in zip(builders, plan.statements, strict=True):
                    async with dispatch.stream(statement) as cursor:
                        if plan.decision.engine == "sql_pushdown":
                            result = await _pushed(graph, builder.branch, cursor, plan.decision.dialect)
                        else:
                            result = await _reference(graph, builder, cursor)
                    reduced[builder.fact.fact_id] = result
        except TimeoutError:
            raise Refusal("read_timeout", "只读查询超时，未使用部分结果。") from None
        except engine.SnapshotTampered:
            raise Refusal("snapshot_changed", "快照完整性核验失败。") from None
        except (SQLAlchemyError, ro.ReadUnavailable, SqlRejected, OSError, ValueError, OverflowError):
            raise Refusal("read_unavailable", "未能完成只读事务或精确计算。") from None
        groups = builders[0].branch.aggregate.group_terms
        total, operands, rows, supports = rollup.align_v2(graph, reduced, groups, dispatch.raw_counts)
        root = plan.logical.nodes[plan.logical.root_id]
        shown, hidden = rollup.display_v2(graph, rows, root.display if isinstance(root, DisplayProjectNode) else None)
        replay = {**coordinates, "source_pins": plan.source_pins, "actor_domain": plan.actor_domain,
                  "decision": plan.decision.wire(), "release_fingerprint": plan.logical.release_fingerprint,
                  "parent_support": supports, "raw_counts": dispatch.raw_counts,
                  "queries": dispatch.reads, "partition_digest": digest(rows),
                  "aggregate_rows": sum(len(cells) for cells in reduced.values())}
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
