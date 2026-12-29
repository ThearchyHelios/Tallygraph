"""Execute a pinned metric DAG on shared source snapshots. Replay uses only sealed facts."""

from __future__ import annotations

from datetime import datetime

from pydantic import ValidationError

from ..contracts import Refusal, digest, number, require
from ..tsm.identity import execution_coordinates
from ..v2_contracts import (
    AssuranceReceipt,
    CommonWatermarkClosure,
    CompositeExecutionResultV3,
    ExecutionRequestV2,
    ExecutionResultV2,
    MetricDagBundle,
    MetricDependencyPin,
    PhysicalPlan,
    local_fact_subgraph,
)
from . import assurance, rollup
from .executor_v2 import PlanExecutor
from .planner_v2 import Side
from .planning import composite_source_requirements
from .pushdown import validate_pins


def _releases(bundle):
    for rid in bundle.topological_releases:
        yield bundle.resolved_releases[rid]
    yield bundle.parent_release


def _edges(graph):
    return {nid: fn.metric_ref.release_id for nid, fn in graph.formulas.items() if fn.metric_ref}


def _inputs(bundle, request, side):
    # These models contain mutable maps and support model_copy(update=...). Validate the
    # entire wire again before resolving authorizations or opening any source.
    try:
        bundle = MetricDagBundle.model_validate(bundle.wire())
        request = ExecutionRequestV2.model_validate(request.wire())
    except (TypeError, ValueError, AttributeError):
        raise Refusal("metric_ref", "跨指标依赖或请求无效。") from None
    require(
        bundle.topological_releases and request.release_id == bundle.parent_release.release_id,
        "metric_ref",
        "请求必须指定已解析的复合指标父发布。",
    )
    execution_coordinates(bundle.parent_release.definition, request, side)
    dimensions = {}
    terms = set(request.groups)
    if request.scope_filters:
        terms.update(request.scope_filters.referenced_terms())
    for release in _releases(bundle):
        graph = release.definition
        require(not graph.scalar_only, "workflow_required", "标量发布需经固定工作流提供可回放的执行证明。")
        require(
            request.purpose in graph.binding.uses and (graph.lifecycle == "published" or request.purpose == "explore"),
            "use_denied",
            "父发布或依赖未获准用于该用途。",
            status=403,
        )
        for term in terms & graph.glossary.terms.keys():
            spec = graph.glossary.terms[term]
            identity = (spec.kind, spec.value_kind, spec.unit)
            require(
                dimensions.setdefault(term, identity) == identity,
                "role_alignment",
                "跨指标分组或筛选字段的类型或单位不一致。",
            )
    return bundle, request


def _fact_plans(bundle, request):
    for release in _releases(bundle):
        graph = release.definition
        if graph.facts:
            if _edges(graph):
                graph = local_fact_subgraph(graph)
                fingerprint = digest(graph.wire())
            else:
                fingerprint = release.fingerprint
            yield graph, request.model_copy(update={"release_id": release.release_id}), fingerprint


def preview_composite(
    bundle: MetricDagBundle,
    request: ExecutionRequestV2,
    *,
    executor: PlanExecutor,
    side: Side = "target",
    force_reference_engine=False,
) -> dict[str, PhysicalPlan]:
    """Plans keyed by owning release, including the local part of each hybrid, in read order."""
    bundle, request = _inputs(bundle, request, side)
    validate_pins(bundle, executor.source_pins)
    return {
        req.release_id: executor.for_graph(graph).preview(
            graph, req, release_fingerprint=fp, side=side, force_reference_engine=force_reference_engine
        )
        for graph, req, fp in _fact_plans(bundle, request)
    }


async def execute_composite(
    bundle: MetricDagBundle,
    request: ExecutionRequestV2,
    *,
    executor: PlanExecutor,
    side: Side = "target",
    force_reference_engine=False,
) -> CompositeExecutionResultV3:
    """Read each unique fact-backed release once, never re-opening a shared live source."""
    bundle, request = _inputs(bundle, request, side)
    validate_pins(bundle, executor.source_pins)
    remaining = min(executor.query_budget, request.query_budget)
    timeout = min(executor.timeout_s, request.timeout_s)
    results = {}
    async with executor.snapshot(composite_source_requirements(bundle), timeout) as snapshot:
        for graph, req, fingerprint in _fact_plans(bundle, request):
            require(remaining > 0, "query_budget", "跨指标核验与计算超过查询预算。")
            scoped = executor.for_graph(graph, query_budget=remaining, snapshot=snapshot)
            result = await scoped.run(
                graph, req, release_fingerprint=fingerprint, side=side, force_reference_engine=force_reference_engine
            )
            remaining -= len(result.replay_material["queries"])
            results[req.release_id] = result
    try:
        return _assemble(bundle, request, side, results, executor.actor_domain)
    except ValidationError:
        raise Refusal("replay_proof", "无法封存复合指标的执行结果与依赖证明。") from None


async def execute_composite_request(
    session,
    principal,
    bundle: MetricDagBundle,
    request: ExecutionRequestV2,
    *,
    side: Side = "target",
    force_reference_engine=False,
    source_pins=None,
    meter=None,
    query_budget=None,
    row_budget=None,
) -> CompositeExecutionResultV3:
    """Host entry point. Authorization and source resolution cover the complete dependency set."""
    bundle, request = _inputs(bundle, request, side)
    executor = await PlanExecutor.from_session(
        session,
        principal,
        bundle,
        source_pins=source_pins,
        meter=meter,
        timeout_s=request.timeout_s,
        query_budget=request.query_budget if query_budget is None else query_budget,
        row_budget=row_budget,
    )
    return await execute_composite(
        bundle, request, executor=executor, side=side, force_reference_engine=force_reference_engine
    )


def _target(graph, request):
    return (
        max(request.requested_assurance, graph.assurance.minimum_publish_level)
        if graph.lifecycle == "published"
        else request.requested_assurance
    )


def _receipt(graph, request, children, local):
    inputs = [child.assurance for child in children.values()]
    if local:
        inputs.append(local.assurance)
    achieved = min(r.achieved_level for r in inputs)
    target = _target(graph, request)
    require(achieved >= target, "population_gap", "局部或依赖指标未达到请求的完整度。")
    missing = set.union(*(set(r.missing_days) for r in inputs))
    empty = set.intersection(*(set(r.verified_empty_days) for r in inputs))
    limits = list(dict.fromkeys(limit for r in inputs for limit in r.claim_limits))
    controls = {rid: child.assurance.control_digest for rid, child in children.items()}
    return AssuranceReceipt(
        requested_level=target,
        achieved_level=achieved,
        trust_label=assurance.trust_label(achieved),
        allow_empty_days=graph.assurance.allow_empty_days,
        verified_empty_days=sorted(empty - missing),
        missing_days=sorted(missing),
        claim_limits=limits,
        numeric_mode=graph.numeric.mode,
        control_digest=digest([controls, local.assurance.control_digest if local else None])
        if achieved != "L1"
        else None,
        fact_proofs=local.assurance.fact_proofs if local else {},
    )


def _union(materials, field):
    merged = {}
    for material in materials:
        for sid, value in material[field].items():
            require(merged.setdefault(sid, value) == value, "source_changed", "共享来源快照或方言不一致。")
    return merged


def _compose(release, request, side, domain, dag_digest, children, local, reads, additive):
    graph, rid = release.definition, release.release_id
    receipt = _receipt(graph, request, children, local)
    total, refs, rows, complete = rollup.align_composite(graph, request.groups, local, children, additive)
    shown, hidden = rollup.display_v2(graph, rows, request.display)
    # The support key is qualified only when crossing a release boundary. Child
    # receipts retain their local fact IDs, even if another branch uses the same IDs.
    support = {
        (fid if owner == rid else f"{owner}:{fid}"): count
        for owner, material in reads.items()
        for fid, count in material["parent_support"].items()
    }
    require(
        all(not n or n >= graph.policy.min_group_size for n in support.values()),
        "small_population",
        "子指标总体低于复合指标的最小样本量。",
    )
    coordinates = execution_coordinates(graph, request.model_copy(update={"release_id": rid}), side)
    pins = _union(reads.values(), "source_pins")
    display = request.display.wire() if request.display else None
    plans = {key: child.plan_id for key, child in children.items()}
    plan_id = digest(
        [
            dag_digest,
            coordinates,
            display,
            domain,
            pins,
            request.requested_assurance,
            receipt.requested_level,
            plans,
            local.plan_id if local else None,
        ]
    )
    replay = {
        **coordinates,
        "release_fingerprint": release.fingerprint,
        "actor_domain": domain,
        "source_pins": pins,
        "source_dialects": _union(reads.values(), "source_dialects"),
        "composite_support": support,
        "metric_ref_values": refs,
        "retain_parent_total": True,
        "dependency_queries": [query for material in reads.values() for query in material["queries"]],
        "partition_digest": digest(rows),
        "additive": additive,
        "partition_complete": complete,
        "child_digests": {key: digest(child.wire()) for key, child in children.items()},
        "local_digest": digest(local.wire()) if local else None,
    }
    operands = local.parent_operands if local else {}
    replay["proof_digest"] = digest([plan_id, replay, receipt.wire(), operands, total, shown, hidden])
    return ExecutionResultV2(
        plan_id=plan_id,
        parent_total=total,
        parent_operands=operands,
        full_partitions=rows,
        displayed_rows=shown,
        hidden_net=hidden,
        assurance=receipt,
        replay_material=replay,
    )


def _minimum(marks: list[datetime | None]) -> datetime | None:
    return min(marks) if marks and None not in marks else None


def _assemble(bundle, request, side, facts, domain):
    """The same pure bottom-up pass seals live results and reconstructs offline observations."""
    root = bundle.parent_release
    dag_digest = digest(bundle.wire())
    results, hybrids, provenance, additive, watermarks = {}, {}, {}, {}, {}
    parent_local_wm = parent_local_level = None
    references = {rid: [] for rid in bundle.topological_releases}
    for release in _releases(bundle):
        rid, graph = release.release_id, release.definition
        edges = _edges(graph)
        for node, child in edges.items():
            references[child].append(f"{rid}:{node}")
        children = {child: results[child] for child in sorted(set(edges.values()))}
        local = facts[rid] if graph.facts else None
        owners = set().union(*(provenance[child] for child in children))
        marks = [watermarks[child] for child in children]
        if local:
            owners.add(rid)
            require("parent_digest" in local.replay_material, "replay_proof", "复合发布的局部回执缺少父值摘要。")
            require(
                local.assurance.requested_level == _target(graph, request), "replay_proof", "局部执行完整度请求不符。"
            )
            local_wm = assurance.latest_closed_watermark(graph, local)
            marks.append(local_wm)
            if rid == root.release_id:
                parent_local_wm, parent_local_level = local_wm, local.assurance.achieved_level
        provenance[rid] = owners
        watermarks[rid] = _minimum(marks)
        additive[rid] = rollup.composite_additive(graph, additive)
        if children:
            if local:
                hybrids[rid] = local
            reads = {owner: res.replay_material for owner, res in facts.items() if owner in owners}
            results[rid] = _compose(release, request, side, domain, dag_digest, children, local, reads, additive[rid])
        else:
            results[rid] = local

    units = bundle.resolved_units()
    pins, aliases = [], {}
    for rid in bundle.topological_releases:
        release, child = bundle.resolved_releases[rid], results[rid]
        refs = sorted(references[rid])
        aliases.update(dict.fromkeys(refs[1:], rid))
        pins.append(
            MetricDependencyPin(
                release_id=rid,
                object_id=release.definition.object_id,
                version=release.version,
                release_fingerprint=release.fingerprint,
                graph_fingerprint=digest(release.definition.wire()),
                referenced_nodes=refs,
                unit=units[rid],
                achieved_level=child.assurance.achieved_level,
                source_pins=child.replay_material["source_pins"],
                latest_closed_watermark=watermarks[rid],
                parent_total=child.parent_total,
            )
        )
    # Dependency pins describe subtrees. A hybrid root's own observation has
    # no dependency pin and must participate separately in both minima.
    closure_marks = {p.release_id: p.latest_closed_watermark for p in pins}
    levels = [p.achieved_level for p in pins]
    if root.definition.facts:
        closure_marks[root.release_id] = parent_local_wm
        levels.append(parent_local_level)
    closure = CommonWatermarkClosure(
        parent_release_id=root.release_id,
        parent_fingerprint=root.fingerprint,
        period=request.reference_period if side == "reference" else request.period,
        as_of=request.as_of,
        calendar=root.definition.binding.calendar,
        dependencies=pins,
        parent_has_local_facts=bool(root.definition.facts),
        parent_local_watermark=parent_local_wm,
        parent_local_achieved_level=parent_local_level,
        common_watermark=_minimum(list(closure_marks.values())),
        minimum_achieved_level=min(levels),
        incomplete_watermarks=sorted(rid for rid, mark in closure_marks.items() if mark is None),
    )
    parent = results.pop(root.release_id)
    require(
        len(parent.replay_material["dependency_queries"]) <= request.query_budget,
        "query_budget",
        "复合指标超过总查询预算。",
    )
    # The frozen contract invokes assurance.verify_replay_proofs on every fact and
    # hybrid subgraph, including L1, and checks all pinned coordinates and watermarks.
    return CompositeExecutionResultV3(
        dag=bundle,
        parent_result=parent,
        child_results=results,
        watermark_closure=closure,
        reused_child_aliases=aliases,
        hybrid_local_results=hybrids,
        replay_displays={rid: request.display for rid in facts if request.display},
    )


def _verify_cells(graph, request, result):
    """Re-evaluate leaf formulas and D from independent operand values and support counts."""

    def values(raw, names):
        return {oid: number(raw[oid]) for oid in names}

    material = result.replay_material
    require("parent_digest" in material, "replay_proof", "复合发布的局部回执缺少父值摘要。")
    states = material.get("reduction_states", {})
    require(isinstance(states, dict), "replay_proof", "reduction_states 格式不符。")
    reduced = {}
    for fid in graph.facts:
        operands = [name for name, op in graph.operands.items() if op.fact_id == fid]

        cells = {None: (material["parent_support"][fid], values(result.parent_operands, operands))}
        for row in result.full_partitions:
            size = row["support"][fid]
            if size:
                key = tuple(row["members"])
                require(key not in cells, "replay_proof", "封存分区成员重复。")
                cells[key] = size, values(row["operands"], operands)
        reduced[fid] = cells
    total, operands, rows, _ = rollup.align_v2(
        graph,
        reduced,
        request.groups,
        material["raw_counts"],
        reduction_states=states,
        period=request.reference_period if material["side"] == "reference" else request.period,
        rule_schedules=material["rule_schedules"],
        fact_proofs=result.assurance.fact_proofs,
    )
    shown, hidden = rollup.display_v2(graph, rows, request.display)
    require(
        digest([total, operands, rows, shown, hidden])
        == digest(
            [
                result.parent_total,
                result.parent_operands,
                result.full_partitions,
                result.displayed_rows,
                result.hidden_net,
            ]
        ),
        "replay_proof",
        "事实分区、父值或展示掩码与精确重算不一致。",
    )


def verify_composite_replay(
    composite: CompositeExecutionResultV3, request: ExecutionRequestV2, *, side: Side = "target"
) -> None:
    """Rebuild a canonical, contract-validated composite without resolving or opening a source."""
    try:
        bundle, request = _inputs(composite.dag, request, side)
        facts = {}
        for graph, req, _ in _fact_plans(bundle, request):
            rid = req.release_id
            owner = bundle.resolved_releases.get(rid, bundle.parent_release)
            saved = (composite.hybrid_local_results if _edges(owner.definition) else composite.child_results)[rid]
            result = ExecutionResultV2.model_validate(saved.wire())
            _verify_cells(graph, req, result)
            facts[rid] = result
        expected = _assemble(bundle, request, side, facts, composite.parent_result.replay_material["actor_domain"])
        require(
            digest(expected.wire()) == digest(composite.wire()),
            "replay_proof",
            "复合指标封存回执与依赖重算结果不一致。",
        )
    except (Refusal, KeyError, TypeError, IndexError, ValueError, AttributeError, OverflowError):
        raise Refusal("replay_proof", "复合指标、依赖回执或完整性证明无法核验。") from None
