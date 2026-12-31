"""Host coordination. The planner hand-off is deliberately acyclic."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import new_id, utcnow
from app.db.models_tally import TallyAction, TallyRecord
from app.engine.issuance import decide_tier

from .. import editions
from ..contracts import AnalysisOptions, Json, Refusal, Search, digest, exact, number, require
from ..tae import analysis
from ..tae.analysis import METHODS, analyze
from ..tae.requirements import contribution, requirements
from ..tae.version import VersionEvidence
from ..tse import aggregate, assurance, composite, executor_v2, facts, planning, reader, rollup, materials as contracts
from ..tse.request import Request, member_scope
from ..tsm.binding import Tables
from ..tsm.capabilities import restriction
from ..tsm.evaluation import comparable_windows, dimensions
from ..tsm.glossary import GlossaryRenderer
from ..tsm.graph import Scoped
from ..tsm.identity import restatement
from ..tsm.metrics import references
from ..tsm.model import ModelRevision
from ..v2_contracts import (EDITION_V3, AnalysisGoal, AnalysisPlanV3, AxisDiscoveryResult,
                            CompositeExecutionResultV3, MetricDagBundle, ObservationReuseRef)
from ..v2_contracts import DefinitionGraph, ExecutionRequestV2, ExecutionResultV2, PhysicalPlan, ReleaseWrapperV2
from . import access, actions, governance, learn_completeness, native, records, verification
from .access import Release, authorize, check_release_labels, current_sources, grant_generation, identity, validate_actor


@dataclass(frozen=True)
class Planned:
    release: Release
    bound: planning.Bound
    plan: Json

    @property
    def choice(self) -> Json:
        require(self.plan["selected"], "no_path", "没有满足全部必需条件的执行路径。")
        return next(c for c in self.plan["choices"] if c["key"] == self.plan["selected"])


def options_of(q: Request) -> AnalysisOptions:
    return AnalysisOptions.model_validate(q.model_dump(include=set(AnalysisOptions.model_fields)))


def check_enabled(r: Release, operations: set[str]) -> None:
    for op in sorted(operations):
        if reason := restriction(r.d if isinstance(r.d, DefinitionGraph) else r.d.model, op, r.head.disabled):
            raise Refusal("operation_disabled", reason, status=409)


@dataclass(frozen=True)
class PlannedV2:
    release: ReleaseWrapperV2
    previous: ReleaseWrapperV2 | None
    vector: Json
    physical: dict[str, PhysicalPlan]
    public: Json
    grant_generation: int


def _wrapper(rel: Release) -> ReleaseWrapperV2:
    return governance.release_wrapper(rel)


async def _previous(s, p, rel, q, *, historical=False, anchor=None):
    if q.purpose != "restate":
        return None
    uid = rel.row.manifest["previous"]
    require(uid and (q.reference_period or anchor), "version_material", "重述需要上版发布及参照业务窗或原件。")
    prior = await authorize(s, p, uid, purpose="restate", historical=historical)
    require(prior.row.family == rel.row.family and prior.row.version < rel.row.version
            and (historical or rel.head.release_id == rel.row.id),
            "wrong_lineage", "只能沿同一口径按现行发布重述。")
    if not historical:
        check_enabled(prior, {"C10"})
    previous = _wrapper(prior)
    # TAE requires a common execution domain for the C04 pair. A refreshed
    # input cannot stand in for the preceding release's approved snapshot.
    if q.reference_period:
        require(previous.definition.provenance["evidence"]["pins"] == _wrapper(rel).definition.provenance["evidence"]["pins"],
                "different_scope", "两次发布的来源快照不同，不能按同一输入重述。", status=409)
    return previous


def _restatement_origin(p, anchor, previous, release, q):
    if not anchor:
        return None
    require(previous and anchor.kind == "analysis_v2" and anchor.actor_id == identity(p)
            and anchor.release_id == previous.release_id, "wrong_anchor", "需要本人在上版口径的分析原件。")
    old = ExecutionRequestV2.model_validate(anchor.body["request"])
    require(old.model_copy(update={"release_id": release.release_id, "purpose": "restate"}) == q,
            "different_scope", "重述必须沿用原问题的窗口、筛选及展示范围。")
    changes = restatement(previous.definition, release.definition, q.groups)
    return dict(kind="restate", original=anchor.id, original_hash=anchor.fingerprint, version=previous.version,
                fixed_groups=q.groups, semantic_changes=changes,
                same_batch=previous.definition.provenance["evidence"]["pins"] == release.definition.provenance["evidence"]["pins"])


async def _v2_sources(s, p, rel):
    # Recheck the exact catalog, connection identities and snapshot content
    # approved with the sealed trial. No SQL against business sources here.
    graph = _wrapper(rel).definition
    approved = rel.row.manifest["contracts"]["paths"]
    if isinstance(rel.d, DefinitionGraph):
        meta = await access.graph_metadata(s, p, graph)
        key = graph.binding.key
    else:
        meta = await reader.describe_sources(s, rel.d.program.links(), p)
        path, = rel.d.binding.implementations
        key = path.key
    vector = meta["vector"]
    required = planning.v2_source_requirements(graph)
    require(vector.keys() == required.keys() and all(not pin or vector[sid]["snapshot"] == pin
                                                    for sid, pin in required.items())
            and governance.pin_metadata(meta) == approved[key] and all(
        graph.provenance["evidence"]["pins"].get(sid) == digest([v["snapshot"], v["sha"], v["source"]])
        for sid, v in vector.items()), "binding_drift", "来源、字段或批次与发布依据不符。", status=409)
    return vector


def _source_pins(vector):
    # A live connection ID binds access and routing only. It is never proof of
    # repeatable content across independently opened transactions.
    return {sid: v["snapshot"] or v["source"] for sid, v in vector.items()}


def _check_as_of(value):
    if value is None:
        return
    try:
        access.checked_instant(value)
    except ValueError as exc:
        raise Refusal("invalid_cutoff", str(exc)) from exc
    require(value <= utcnow(), "future_cutoff", "不能使用未来的知识时点。")


async def _prepare_v2(s, p, rel, q, *, force_reference_engine=False, anchor=None) -> PlannedV2:
    release = _wrapper(rel)
    graph = release.definition
    await check_release_labels(s, rel.d, graph)
    ops = {"C01"}
    if q.groups:
        ops.add("C02")
    if q.reference_period:
        ops.add("C04")
    if q.purpose == "restate":
        ops.add("C10")
    check_enabled(rel, ops)
    _check_as_of(q.as_of)
    require(set(q.groups) <= dimensions(graph), "different_grain", "分组必须使用已批准的业务维度。")
    previous = await _previous(s, p, rel, q, anchor=anchor)
    if previous and q.reference_period:
        a, b = q.period, q.reference_period
        require(a.start != b.start and comparable_windows(graph.policy.unequal_months,
                dict(a.wire(), days=a.days), dict(b.wire(), days=b.days)),
                "calendar_mismatch", "重述需要两个可比较的业务窗口。")
        require(graph.policy.compare != "relative", "version_quantity", "跨版分配需要绝对量或百分点。")
        restatement(previous.definition, graph, q.groups)
    origin = _restatement_origin(p, anchor, previous, release, q)
    vector = await _v2_sources(s, p, rel)
    pins = _source_pins(vector)
    compiler = await executor_v2.PlanExecutor.from_session(s, p, graph, source_pins=pins)
    sides = ("target", "reference") if q.reference_period else ("target",)
    physical = {side: compiler.preview(graph, q, release_fingerprint=release.fingerprint, side=side,
                                       force_reference_engine=force_reference_engine) for side in sides}
    target = physical["target"]
    generation = await grant_generation(s, p)
    plan_id = digest([q.wire(), rel.context, identity(p), generation, p.key_id, p.mode, vector, origin,
                      previous.fingerprint if previous else None,
                      {side: plan.plan_id for side, plan in physical.items()}])
    renderer = GlossaryRenderer()
    definition, population = renderer.render_definition(graph)
    if q.scope_filters:
        population += " 且 " + renderer.render_predicate(q.scope_filters, graph.glossary)
    public = dict(plan_id=plan_id, trust_label=rel.row.manifest["trust_label"],
                  assurance=dict(target_level=target.logical.assurance_target,
                                 requested_level=q.requested_assurance,
                                 allow_empty_days=graph.assurance.allow_empty_days),
                  engine=target.decision.engine, source_pins=pins if p.at_least("builder") else {
                      f"T{i}": digest([sid, pin]) for i, (sid, pin) in enumerate(sorted(pins.items()), 1)},
                  rendered_definition=definition,
                  rendered_population=population,
                  dimensions={k: graph.glossary.label_of(k) for k in sorted(dimensions(graph))})
    if origin:
        public["origin"] = origin
    return PlannedV2(release, previous, vector, physical, public, generation)


async def plan_v2(s: AsyncSession, p: Principal, q: ExecutionRequestV2, *, anchor_id: str | None = None) -> Json:
    """Preview an authorized request using catalog metadata alone."""
    await validate_actor(s, p)
    rel = await authorize(s, p, q.release_id, purpose=q.purpose)
    anchor = (await records.load(s, p, anchor_id))[anchor_id] if anchor_id else None
    if isinstance(rel.d, DefinitionGraph) and references(rel.d):
        return (await _preview_analysis(s, p, rel, q, _default_goal(q), (), anchor=anchor)).public
    return (await _prepare_v2(s, p, rel, q, anchor=anchor)).public


def _analyze_v2(release, previous, q, results, disabled, label, edition=None):
    graph = release.definition
    target, reference = results["target"], results.get("reference")
    require(set(results) == ({"target", "reference"} if q.reference_period else {"target"}),
            "missing_side", "执行回执与请求端点不符。")
    for result in results.values():
        require(result.assurance.trust_label == label, "trust_label", "观测与发布的保障标识不符。")
        shown, hidden = rollup.display_v2(graph, result.full_partitions, q.display)
        require(digest([shown, hidden]) == digest([result.displayed_rows, result.hidden_net]),
                "display_mismatch", "展示掩码与完整分区不符。")
    operations = []
    version = None
    if reference:
        basis = contribution(graph)
        if q.groups and basis:
            operations.append(basis)
        if graph.output in graph.formulas:
            operations.append("C07")
        if len(q.groups) >= 2 and basis:
            operations.append("C08")
        if previous:
            # C10 restates the prior window under the new rule. The allocator
            # independently validates both versions and the prior input pins.
            version = VersionEvidence(previous, {"10": reference, "11": target})
            operations.append("C10")
    options = AnalysisOptions(operations=[op for op in operations if not restriction(graph, op, disabled)])
    if edition is None:
        edition = analysis.EDITION_V2_2 if q.groups and "C07" in options.operations else analysis.EDITION_V2
    require(edition in (analysis.EDITION_V2, analysis.EDITION_V2_2), "method_unavailable", "无法核实原分析方法。")
    analyze_graph = analysis.analyze_v2_2 if edition == analysis.EDITION_V2_2 else analysis.analyze_v2
    result = analyze_graph(graph, q, target, reference, options=options, disabled=tuple(disabled),
                           release=release, version=version)
    # A single-window share is not a two-window contribution. Mask D only
    # after C05/C06 has proved the full accounting identity.
    views = result["views"]
    view = views.get("C06") or views.get("C05") or (views.get("C07") or {}).get("drilldown")
    material = target.replay_material
    return dict(analysis=result, claims=result["claims"], trust_label=label, assurance=target.assurance.wire(),
                parent_total=target.parent_total, parent_operands=target.parent_operands,
                engine=material["decision"]["engine"], aggregate_rows=material["aggregate_rows"],
                displayed_rows=view["rows"] if view else target.displayed_rows,
                hidden_net=view.get("hidden_net") if view else target.hidden_net)


def _cost_v2(results):
    reads = [r for result in results.values() for r in result.replay_material["queries"]]
    return dict(queries=len(reads), rows=sum(r["rows"] for r in reads))


@dataclass(frozen=True)
class AnalysisPreview:
    release: ReleaseWrapperV2
    request: ExecutionRequestV2
    bundle: MetricDagBundle | None
    children: dict[str, Release]
    vector: Json
    generation: int
    disabled: list[str]
    methods: AnalysisPlanV3
    reused: dict[str, TallyRecord]
    public: Json


def _default_goal(q):
    comparing = q.reference_period is not None
    name = ("locate_drivers" if q.groups else "formula_decompose") if comparing else "read"
    return AnalysisGoal(goal=name, comparing=comparing, groups=q.groups, allow_auto_axis=False,
                        preferred_methods=["joint_discovery"] if comparing and len(q.groups) >= 2 else [])


async def _metric_context(s, p, rel, q, *, historical=False, labels=()):
    release = _wrapper(rel)
    if not references(release.definition):
        if not historical:
            await check_release_labels(s, rel.d, release.definition, labels=labels, children={})
        return None, {}
    return await governance.resolve_metrics(s, p, release, manifest=rel.row.manifest,
                                            purpose=q.purpose, historical=historical, labels=labels)


async def _analysis_vector(s, p, rel, bundle, children):
    if not bundle:
        return await _v2_sources(s, p, rel)
    meta, vector = await governance.metric_metadata(s, p, bundle, children)
    graph = bundle.parent_release.definition
    require(governance.pin_metadata(meta) == rel.row.manifest["contracts"]["paths"][graph.binding.key]
            and governance.source_evidence(vector) == graph.provenance["evidence"]["pins"],
            "binding_drift", "复合发布的来源或批次与签认依据不符。", status=409)
    return vector


def _parent(result):
    return result.parent_result if isinstance(result, CompositeExecutionResultV3) else result


def _decode_result(value):
    kind = CompositeExecutionResultV3 if "dag" in value else ExecutionResultV2
    return kind.model_validate(value)


def _sides(q):
    return ("target", "reference") if q.reference_period else ("target",)


async def _observations(s, p, record_ids, release, q, vector, domain):
    """Only the server may derive reusable observations, from full verified records owned by this actor."""
    observations, rows = [], {}
    for uid in sorted(set(record_ids)):
        graph = await records.load(s, p, uid)
        row = graph[uid]
        require(row.kind == "analysis_v2" and row.actor_id == identity(p), "not_analysis", "复用需要本人的分析原件。")
        if row.release_id != release.release_id or row.body["manifest"] != release.fingerprint:
            continue
        old = ExecutionRequestV2.model_validate(row.body["request"])
        if (row.body["vector"] != vector or old.purpose != q.purpose or old.as_of != q.as_of
                or old.scope_filters != q.scope_filters or old.groups != q.groups or old.display != q.display
                or old.requested_assurance != q.requested_assurance):
            continue
        if any(event["kind"] != "reviewed" for event in await records.notices(s, graph, p=p)):
            continue
        await verify_v2(s, p, uid)
        for side in _sides(q):
            period = q.period if side == "target" else q.reference_period
            if (old.period if side == "target" else old.reference_period) != period:
                continue
            value = _parent(_decode_result(row.body["results"][side]))
            material = value.replay_material
            if material["actor_domain"] != domain or material["source_pins"] != _source_pins(vector):
                continue
            obs = ObservationReuseRef(observation_id=value.plan_id, side=side, period=period, as_of=q.as_of,
                                      groups=q.groups, release_fingerprint=release.fingerprint, actor_domain=domain,
                                      source_pins_digest=digest(material["source_pins"]))
            observations.append(obs)
            rows.setdefault((side, value.plan_id), row)
    return observations, rows


async def _preview_analysis(s, p, rel, q, goal, record_ids, *, force_reference_engine=False, anchor=None):
    from ..tae.axes import DefaultAxisDiscoverer
    from ..tae.planner import DefaultGoalMethodPlanner

    _check_as_of(q.as_of)
    release = _wrapper(rel)
    g = release.definition
    check_enabled(rel, {"C01"})
    require(goal.comparing == bool(q.reference_period) and (not goal.groups or not q.groups or goal.groups == q.groups),
            "different_grain", "目标与请求的比较窗口或分组不一致。")
    if q.groups and not goal.groups:
        goal = goal.model_copy(update={"groups": q.groups})
    bundle, children = await _metric_context(s, p, rel, q, labels=[*goal.groups, *goal.preferred_methods])
    vector = await _analysis_vector(s, p, rel, bundle, children)
    pins = _source_pins(vector)
    compiler = await executor_v2.PlanExecutor.from_session(s, p, bundle or g, source_pins=pins)
    disabled = sorted(set(rel.head.disabled) | {op for child in children.values()
                                              for op in child.head.disabled if op in ("C01", "C02", "C04", "C10")})
    axes = DefaultAxisDiscoverer().discover_axes(g, bundle=bundle)
    if "C02" in disabled:
        axes = access.disabled_axes(axes)
    groups = list(goal.groups)
    if not groups and goal.allow_auto_axis and goal.goal in ("locate_drivers", "multi_dim_discover"):
        groups = [a.term_id for a in axes.common_axes[:2 if goal.goal == "multi_dim_discover" else 1]]
    require(len(groups) <= 8, "axis_limit", "本次执行最多支持八个维度。")
    q = ExecutionRequestV2.model_validate({**q.wire(), "groups": groups})
    candidates, rows = await _observations(s, p, record_ids, release, q, vector, compiler.actor_domain)
    methods = DefaultGoalMethodPlanner().plan_analysis(
        g, goal, release_fingerprint=release.fingerprint, actor_domain=compiler.actor_domain,
        source_pins_digest=digest(pins), period=q.period, reference_period=q.reference_period, as_of=q.as_of,
        existing_observations=candidates, disabled=tuple(disabled), bundle=bundle)
    reused = {o.side: rows[o.side, o.observation_id] for step in methods.selected_steps for o in step.reused_observations}
    require(not anchor or not reused, "wrong_anchor", "重述与复用观测不能同时提交。")
    previous = await _previous(s, p, rel, q, anchor=anchor)
    origin = _restatement_origin(p, anchor, previous, release, q)
    generation = await grant_generation(s, p)
    plans = {}
    eligible = {a.term_id: a.label for a in axes.common_axes}
    if set(groups) <= eligible.keys():
        for side in _sides(q):
            if bundle:
                steps = composite.preview_composite(bundle, q, executor=compiler, side=side,
                                                    force_reference_engine=force_reference_engine)
            else:
                steps = {q.release_id: compiler.preview(g, q, release_fingerprint=release.fingerprint, side=side,
                                                        force_reference_engine=force_reference_engine)}
            plans[side] = {rid: plan.plan_id for rid, plan in steps.items()}
    plan_id = digest([q.wire(), rel.context, identity(p), generation, p.key_id, p.mode, vector, plans, origin,
                      {rid: r.context for rid, r in children.items()}, methods.plan_id,
                      {side: r.fingerprint for side, r in reused.items()}])
    renderer = GlossaryRenderer()
    definition, population = renderer.render_definition(g, bundle=bundle)
    if q.scope_filters and plans:
        book = next((r.definition.glossary for r in (bundle.resolved_releases.values() if bundle else ())
                     if q.scope_filters.referenced_terms() <= r.definition.glossary.terms.keys()), g.glossary)
        population += " 且 " + renderer.render_predicate(q.scope_filters, book)
    public = dict(plan_id=plan_id, edition=EDITION_V3, analysis_plan=methods.wire(), axis_discovery=axes.wire(),
                  groups=groups, dimensions=eligible, trust_label=rel.row.manifest["trust_label"],
                  engine="composite" if bundle else "graph", rendered_definition=definition,
                  rendered_population=population, source_pins={f"T{i}": digest([sid, pin])
                  for i, (sid, pin) in enumerate(sorted(pins.items()), 1)},
                  assurance=dict(target_level=max(q.requested_assurance, g.assurance.minimum_publish_level),
                                 requested_level=q.requested_assurance, allow_empty_days=g.assurance.allow_empty_days))
    if bundle:
        public["dag"] = access.public_dag(bundle)
    if origin:
        public["origin"] = origin
    return AnalysisPreview(release, q, bundle, children, vector, generation, disabled, methods, reused, public)


async def plan_analysis(s, p, q, goal, *, reuse_record_ids=()):
    await validate_actor(s, p)
    rel = await authorize(s, p, q.release_id, purpose=q.purpose)
    preview = await _preview_analysis(s, p, rel, q, goal, reuse_record_ids)
    return preview.public


def _analyze_v3(release, q, results, disabled, methods, search, cancellation_budget):
    require(set(results) == set(_sides(q)), "missing_side", "执行回执与请求端点不符。")
    target = results["target"]
    parent = _parent(target)
    result = analysis.analyze_v3(release, q, target, results.get("reference"), plan=methods,
                                 options=AnalysisOptions(search=search), disabled=tuple(disabled),
                                 cancellation_budget=cancellation_budget)
    if "C02" in disabled:
        result["axis_discovery"] = access.disabled_axes(AxisDiscoveryResult.model_validate(result["axis_discovery"])).wire()
    views = result["views"]
    view = views.get("C06") or views.get("C05") or (views.get("C07") or {}).get("drilldown")
    public = dict(analysis=result, analysis_plan=result["plan"], axis_discovery=result["axis_discovery"],
                  claims=result["claims"], trust_label=parent.assurance.trust_label, assurance=parent.assurance.wire(),
                  parent_total=parent.parent_total, parent_operands=parent.parent_operands,
                  displayed_rows=view["rows"] if view else parent.displayed_rows,
                  hidden_net=view.get("hidden_net") if view else parent.hidden_net)
    if "C08" in views:
        public["search"] = {k: v for k, v in views["C08"].items() if k not in ("id", "comparison_id")}
    if isinstance(target, CompositeExecutionResultV3):
        leaves = [*target.hybrid_local_results.values(),
                  *(child for child in target.child_results.values() if "queries" in child.replay_material)]
        public.update(engine="composite", dag=access.public_dag(target.dag),
                      aggregate_rows=sum(v.replay_material["aggregate_rows"] for v in leaves),
                      watermark_closure=access.public_closure(target.watermark_closure),
                      reused_child_aliases=target.reused_child_aliases)
        if "reference" in results:
            public["reference_watermark_closure"] = access.public_closure(results["reference"].watermark_closure)
    else:
        public.update(engine=target.replay_material["decision"]["engine"],
                      aggregate_rows=target.replay_material["aggregate_rows"])
    return public


def _analysis_cost(results, reused):
    reads = [q for side, result in results.items() if side not in reused for q in records.statements_of(result)]
    return dict(queries=len(reads), rows=sum(q["rows"] for q in reads))


def _analysis_intent(original, inputs, confirmed, run_id, force, anchor_id):
    return digest([EDITION_V3, original, inputs, confirmed, run_id, force, anchor_id])


async def _execute_analysis(s, p, rel, q, *, goal, key, plan_id, run_id, force_reference_engine,
                            anchor, search, cancellation_budget, reuse_record_ids, discover):
    original = q.wire()
    goal = goal or _default_goal(q)
    search = search or Search()
    require(not discover or (goal.goal == "multi_dim_discover" and search.depth >= 2),
            "joint_required", "发现需要联合维度分析目标和至少两层搜索。")
    require(type(cancellation_budget) is int and 1 <= cancellation_budget <= 512,
            "search_budget", "必须保留正负抵消探索额度。")
    inputs = dict(goal=goal.wire(), search=search.wire(), cancellation_budget=cancellation_budget,
                  reuse_record_ids=sorted(set(reuse_record_ids)), discover=discover)
    intent = _analysis_intent(original, inputs, plan_id, run_id, force_reference_engine, anchor and anchor.id)
    if prior := await actions.existing(s, p, "query_v2", key, intent):
        return await records.present(s, p, prior, active_run=run_id)
    preview = await _preview_analysis(s, p, rel, q, goal, reuse_record_ids,
                                      force_reference_engine=force_reference_engine, anchor=anchor)
    q, bundle = preview.request, preview.bundle
    require(plan_id is None or plan_id == preview.public["plan_id"], "stale_plan",
            "发布、输入、权限或快照发生变化，请重新预览。", status=409)
    required = {"C01"}
    if q.groups:
        required.add("C02")
    if q.reference_period:
        required.add("C04")
    if discover:
        required.add("C08")
    require(required <= {step.operation for step in preview.methods.selected_steps}
            and all(step.groups == q.groups for step in preview.methods.selected_steps),
            "plan_unavailable", "预算、授权或公共维度不满足本次执行，请查看规划的排除原因。")
    if q.purpose == "restate":
        check_enabled(rel, {"C10"})
    reused = {side: {"id": r.id, "fingerprint": r.fingerprint} for side, r in preview.reused.items()}
    parents = [anchor.id] if anchor else sorted({r.id for r in preview.reused.values()})
    dependencies = list(bundle.resolved_releases.values()) if bundle else []
    domain = preview.methods.actor_domain
    budget = dict(queries=q.query_budget, timeout_s=q.timeout_s, plan_id=preview.public["plan_id"],
                  full_results=True, reused=reused, grant_generation=preview.generation,
                  dependency_heads={r.row.family: r.head.generation for r in preview.children.values()},
                  **access.registration_budget([preview.release, *dependencies]),
                  scope=digest([q.wire(), preview.vector, domain, preview.disabled, preview.methods.wire()]))
    action = await actions.reserve(s, p, rel, kind="query_v2", purpose=q.purpose, key=key, intent=intent,
                                   vector=preview.vector, budget=budget)
    async with actions.dispatch(s, p, action) as work:
        results = {}
        for side in _sides(q):
            await work.guard()
            if side in reused:
                source = preview.reused[side]
                result = _decode_result(source.body["results"][side])
            else:
                remaining = q.query_budget - work.cost["queries"]
                require(remaining > 0, "query_budget", "核验与计算超过查询预算。")
                kwargs = dict(side=side, source_pins=_source_pins(preview.vector), meter=work, query_budget=remaining,
                              force_reference_engine=force_reference_engine)
                try:
                    if bundle:
                        result = await composite.execute_composite_request(s, p, bundle, q, **kwargs)
                    else:
                        result = await executor_v2.execute_request(s, p, preview.release.definition, q,
                                                                   release_fingerprint=preview.release.fingerprint, **kwargs)
                except Refusal as exc:
                    exc.details = access.public_observation(exc.details)
                    raise
            require(_parent(result).replay_material["actor_domain"] == domain,
                    "scope_changed", "执行期间来源或授权发生变化。", status=409)
            results[side] = result
        current = await authorize(s, p, q.release_id, purpose=q.purpose)
        latest, children = await _metric_context(s, p, current, q)
        require(latest == bundle and await _analysis_vector(s, p, current, latest, children) == preview.vector,
                "binding_drift", "执行期间来源或依赖发布发生变化。", status=409)
        for receipt in reused.values():
            graph = await records.load(s, p, receipt["id"])
            require(graph[receipt["id"]].fingerprint == receipt["fingerprint"]
                    and not any(e["kind"] != "reviewed" for e in await records.notices(s, graph, p=p)),
                    "reuse_changed", "复用的原件已失效。", status=409)
        public = await asyncio.to_thread(_analyze_v3, preview.release, q, results, preview.disabled,
                                         preview.methods, search, cancellation_budget)
        require(not discover or "search" in public, "uncertified_joint", "缺少已核验的全量联合格，不能出具排名。")
        body = dict(request=q.wire(), submitted=original, analysis_input=inputs, plan_id=preview.public["plan_id"],
                    confirmed_plan=plan_id, force_reference_engine=force_reference_engine,
                    disabled=preview.disabled, vector=preview.vector,
                    results={side: result.wire() for side, result in results.items()}, **public)
        if anchor:
            body["origin"] = preview.public["origin"]
        record = actions.seal(s, p, rel, action, kind="analysis_v2", body=body, parents=parents, run_id=run_id)
        for dep in dependencies:
            from .learn_registration import edge
            edge(s, "release", dep.release_id, "record", record.id)
        work.finish(record, **_analysis_cost(body["results"], reused))
    return await records.present(s, p, record.id, active_run=run_id)


async def _verify_analysis(s, p, row, rel, graph):
    data = row.body
    q = ExecutionRequestV2.model_validate(data["request"])
    inputs = data["analysis_input"]
    action = await s.get(TallyAction, row.action_id, populate_existing=True)
    reused = action.reserved["reused"]
    await actions.verify_execution(s, action, data["results"], _analysis_cost(data["results"], reused))
    methods = AnalysisPlanV3.model_validate(data["analysis_plan"])
    origin = data.get("origin")
    anchor = graph[origin["original"]] if origin else None
    parents = [anchor.id] if anchor else sorted({r["id"] for r in reused.values()})
    require(row.release_id == q.release_id == action.release_id and row.purpose == q.purpose == action.purpose
            and row.parents == parents and action.result_id == row.id and action.kind == "query_v2"
            and action.reserved["plan_id"] == data["plan_id"] and action.reserved["full_results"]
            and action.intent == _analysis_intent(data["submitted"], inputs, data["confirmed_plan"], row.run_id,
                                                 data["force_reference_engine"], anchor and anchor.id)
            and action.reserved["scope"] == digest([q.wire(), data["vector"], methods.actor_domain,
                                                    data["disabled"], methods.wire()]),
            "action_mismatch", "原始请求、权限或执行范围与提交事件不符。")
    release = _wrapper(rel)
    previous = await _previous(s, p, rel, q, historical=True, anchor=anchor)
    require(origin == _restatement_origin(p, anchor, previous, release, q), "wrong_anchor", "封存的重述原件不符。")
    bundle, _ = await _metric_context(s, p, rel, q, historical=True)
    results = {}
    for side, value in data["results"].items():
        if side in reused:
            source = graph[reused[side]["id"]]
            require(source.id in inputs["reuse_record_ids"] and source.release_id == row.release_id
                    and source.fingerprint == reused[side]["fingerprint"]
                    and digest(source.body["results"][side]) == digest(value),
                    "reuse_changed", "复用的观测与原件不符。")
        result = _decode_result(value)
        material = _parent(result).replay_material
        require(material["source_pins"] == _source_pins(data["vector"]) and material["actor_domain"] == methods.actor_domain,
                "scope_changed", "封存的输入或授权不符。")
        if bundle:
            require(result.dag == bundle, "release_mismatch", "复合执行依据与固定发布不一致。")
            await asyncio.to_thread(composite.verify_composite_replay, result, q, side=side)
        else:
            await asyncio.to_thread(assurance.verify_replay_proofs, release.definition, q, result, side=side,
                                    release_fingerprint=release.fingerprint)
        results[side] = result
    replay = await asyncio.to_thread(_analyze_v3, release, q, results, data["disabled"], methods,
                                     Search.model_validate(inputs["search"]), inputs["cancellation_budget"])
    require(digest(replay) == digest({key: data[key] for key in replay}), "analysis_mismatch",
            "封存的分析、展示或闭合依据与回放不符。")
    return dict(id=row.id, verified=True, scope="sealed_execution_results", edition=EDITION_V3,
                trust_label=replay["trust_label"], checks=["committed_result_digest", *replay],
                notices=await records.notices(s, graph, p=p))


async def execute_v2(s: AsyncSession, p: Principal, q: ExecutionRequestV2, *, key: str,
                     plan_id: str | None = None, run_id: str | None = None,
                     force_reference_engine: bool = False, anchor_id: str | None = None,
                     goal: AnalysisGoal | None = None, search: Search | None = None,
                     cancellation_budget: int = 1, reuse_record_ids=(), discover=False) -> Json:
    """One fenced action for the whole request, including proofs on both sides."""
    await validate_actor(s, p)
    rel = await authorize(s, p, q.release_id, purpose=q.purpose)
    anchor = (await records.load(s, p, anchor_id))[anchor_id] if anchor_id else None
    if goal or discover or isinstance(rel.d, DefinitionGraph) and references(rel.d):
        return await _execute_analysis(s, p, rel, q, goal=goal, key=key, plan_id=plan_id, run_id=run_id,
                                       force_reference_engine=force_reference_engine, anchor=anchor, search=search,
                                       cancellation_budget=cancellation_budget, reuse_record_ids=reuse_record_ids,
                                       discover=discover)
    require(not reuse_record_ids and not search and cancellation_budget == 1,
            "goal_required", "复用观测与搜索选项需要指定分析目标。")
    parents = [anchor.id] if anchor else []
    intent = digest([q.wire(), plan_id, run_id, force_reference_engine, parents])
    if prior := await actions.existing(s, p, "query_v2", key, intent):
        return await records.present(s, p, prior, active_run=run_id)
    plan = await _prepare_v2(s, p, rel, q, force_reference_engine=force_reference_engine, anchor=anchor)
    require(plan_id is None or plan_id == plan.public["plan_id"], "stale_plan",
            "发布、输入、权限或快照发生变化，请重新预览。", status=409)
    budget = dict(queries=q.query_budget, timeout_s=q.timeout_s, plan_id=plan.public["plan_id"], fact_proofs=True,
                  grant_generation=plan.grant_generation,
                  **access.registration_budget((plan.release, plan.previous)),
                  scope=digest([plan.vector, plan.physical["target"].actor_domain, rel.head.disabled]))
    action = await actions.reserve(s, p, rel, kind="query_v2", purpose=q.purpose, key=key, intent=intent,
                                   vector=plan.vector, budget=budget)
    async with actions.dispatch(s, p, action) as work:
        results = {}
        for side, physical in plan.physical.items():
            await work.guard()
            remaining = q.query_budget - work.cost["queries"]
            require(remaining > 0, "query_budget", "两端核验与计算超过查询预算。")
            try:
                result = await executor_v2.execute_request(
                    s, p, plan.release.definition, q, side=side, release_fingerprint=plan.release.fingerprint,
                    source_pins=physical.source_pins, force_reference_engine=force_reference_engine,
                    meter=work, query_budget=remaining)
            except Refusal as exc:
                if not p.at_least("builder"):
                    exc.details = access.public_observation(exc.details)
                raise
            require(result.replay_material["actor_domain"] == physical.actor_domain,
                    "scope_changed", "执行期间来源或授权发生变化。", status=409)
            results[side] = result
        current = await authorize(s, p, q.release_id, purpose=q.purpose)
        require(await _v2_sources(s, p, current) == plan.vector
                and await _previous(s, p, current, q, anchor=anchor) == plan.previous,
                "binding_drift", "执行期间来源或参照依据发生变化。", status=409)
        disabled = list(current.head.disabled)
        public = await asyncio.to_thread(_analyze_v2, plan.release, plan.previous, q, results, disabled,
                                         plan.public["trust_label"])
        body = dict(request=q.wire(), plan_id=plan.public["plan_id"], confirmed_plan=plan_id,
                    force_reference_engine=force_reference_engine, disabled=disabled, vector=plan.vector,
                    results={side: result.wire() for side, result in results.items()}, **public)
        if anchor:
            body["origin"] = plan.public["origin"]
        record = actions.seal(s, p, rel, action, kind="analysis_v2", body=body, parents=parents, run_id=run_id)
        if plan.previous:
            from .learn_registration import edge
            edge(s, "release", plan.previous.release_id, "record", record.id)
        work.finish(record, **_cost_v2(results))
    return await records.present(s, p, record.id, active_run=run_id)


async def verify_v2(s: AsyncSession, p: Principal, record_id: str) -> Json:
    """Recheck sealed execution receipts without opening business databases."""
    records_by_id = await records.load(s, p, record_id)
    row = records_by_id[record_id]
    if row.kind == "version" and row.body.get("bitemporal"):
        from .versions import verify_bitemporal
        return await verify_bitemporal(s, p, row)
    require(row.kind == "analysis_v2", "not_analysis", "请选择统一业务定义的分析原件。")
    rel = await authorize(s, p, row.release_id, historical=True)
    data = row.body
    actions.check_graph_method(data)
    try:
        if data["method_manifest"]["edition"] == EDITION_V3:
            return await _verify_analysis(s, p, row, rel, records_by_id)
        q = ExecutionRequestV2.model_validate(data["request"])
        results = {side: ExecutionResultV2.model_validate(value) for side, value in data["results"].items()}
        action = await s.get(TallyAction, row.action_id, populate_existing=True)
        await actions.verify_execution(s, action, data["results"], _cost_v2(results))
        require(q.release_id == row.release_id == action.release_id and q.purpose == row.purpose == action.purpose
                and action.kind == "query_v2" and action.result_id == row.id
                and action.reserved["plan_id"] == data["plan_id"]
                and action.intent == digest([q.wire(), data["confirmed_plan"], row.run_id,
                                             data["force_reference_engine"], row.parents]),
                "action_mismatch", "原操作、执行坐标或消耗与记录不符。")
        material = results["target"].replay_material
        require(action.reserved["scope"] == digest([data["vector"], material["actor_domain"], data["disabled"]])
                and material["source_pins"] == _source_pins(data["vector"]),
                "scope_changed", "封存的来源、授权或允许操作与派发时不符。")
        anchor = records_by_id[row.parents[0]] if row.parents else None
        previous = await _previous(s, p, rel, q, historical=True, anchor=anchor)
        release = _wrapper(rel)
        require(data.get("origin") == _restatement_origin(p, anchor, previous, release, q),
                "wrong_anchor", "重述原件或谱系与封存时不符。")
        for side, result in results.items():
            graph = release.definition
            mat = result.replay_material
            require(mat["source_pins"] == _source_pins(data["vector"])
                    and mat["actor_domain"] == material["actor_domain"], "scope_changed", "两侧输入或授权不符。")
            # Original 2.0 single-fact actions predate per-fact receipts. A
            # stripped proof from a newer action is never a legacy record.
            if (action.reserved.get("fact_proofs") or result.assurance.fact_proofs or "proof_digest" in mat
                    or data["analysis"]["edition"] != analysis.EDITION_V2 or isinstance(rel.d, DefinitionGraph)):
                await asyncio.to_thread(assurance.verify_replay_proofs, graph, q, result, side=side,
                                        release_fingerprint=release.fingerprint)
        replay = await asyncio.to_thread(_analyze_v2, release, previous, q, results, data["disabled"],
                                         rel.row.manifest["trust_label"], data["method_manifest"]["edition"])
        require(digest(replay) == digest({key: data[key] for key in replay}),
                "analysis_mismatch", "分析、保障标识、展示结果或声明与原件不符。")
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError) as exc:
        raise Refusal("contract_drift", "原件缺少可验证的执行回执。") from exc
    return dict(id=row.id, verified=True, scope="sealed_execution_results", edition=replay["analysis"]["edition"],
                trust_label=replay["trust_label"], checks=list(replay), notices=await records.notices(s, records_by_id, p=p))


async def prepare(s: AsyncSession, p: Principal, q: Request, *, purpose: str = "explore",
                  pins: dict[str, str] | None = None) -> Planned:
    rel = await authorize(s, p, q.release_id, purpose=purpose)
    d = rel.d
    require(not isinstance(d, DefinitionGraph), "v2_required", "此发布须使用统一图查询。")
    context = {}
    if isinstance(d, Scoped):
        require(len(q.groups) <= 1, "axis_limit", "此版本每次只核验一个互斥分析轴。")
        context["obligations"] = learn_completeness.query_obligations(d, q)
    if q.question:
        from .intent import lookup
        trace = await lookup(s, p, q)
        require(trace.get("schema") == 4 and trace["manifest"] == rel.row.fingerprint,
                "intent_drift", "请核对本版问题的条件、期间和执行范围。")
        context["intent"] = trace
    _check_as_of(q.as_of)
    bound = _bind_context(planning.bind(d, q, purpose), context)
    needs = demands(bound)
    if trace := context.get("intent"):
        for route in trace["routes"]:
            dest = route["destination"]
            if dest[0] == "claim":
                require(any(n["operation"] == dest[1] and n["required"] for n in needs),
                        "unplanned_goal", "已绑定的目标没有对应的必需分析任务。")
    if any(n["rank"] for n in needs):
        context["axis_method"] = editions.AXIS_METHOD
    # A disabled reference must not be fetched or projected in the preview.
    # All other capabilities are judged separately on each candidate path.
    check_enabled(rel, {n["operation"] for n in needs if n["access"]})
    meta = {}
    for impl in d.binding.implementations:
        try:
            if isinstance(impl, Tables):
                await governance.check_native(s, impl, publishing=False)
                detail = (await reader.describe_sources(s, d.program.links(), p, pins=pins)
                          if isinstance(d, Scoped) else await reader.describe_tables(s, impl, p, pins=pins))
            else:
                detail = await native.preview(s, bound, impl, p)
            require(governance.pin_metadata(detail) == rel.row.manifest["contracts"]["paths"][impl.key],
                    "binding_drift", "批准的物理来源、字段或清单已变化，请重新审核绑定。")
            meta[impl.key] = detail
        except Refusal as exc:
            meta[impl.key] = {"error": exc.message, "code": exc.code}
    methods = {k: editions.active(k, isinstance(d, Scoped))["fingerprint"] for k in ("observation", "analysis")}
    result = planning.plan(bound, needs, meta, context={**rel.context, **context, "methods": methods, "principal": digest(
        [identity(p), p.key_id, p.mode, p.role, sorted(p.groups)])})
    return Planned(rel, bound, result)


def reference_of(rel: Release, target: Json, approval: Json | None) -> Json | None:
    if not approval:
        return None
    return {"id": digest([rel.row.id, approval]), "kind": approval["kind"], "approval": approval,
            "parent": {"value": exact(number(approval["value"]))}, "scope": target["scope"], "release": rel.row.id}


def _read_tables(planned: Planned, path: Tables, raw: dict[str, list[Json]]) -> tuple[Json, Json, Json | None]:
    b, choice = planned.bound, planned.choice
    d, q = b.definition, b.request
    endpoints, materials, reference_issue = {}, {}, None
    for side, window in b.windows.items():
        def collect(groups: list[str]) -> Json:
            return {k: facts.materialize(d.model, k, link, raw[k], d.binding.calendar,
                                         as_of=q.as_of, windows={side: window}, filters=q.filters, groups=groups)[side]
                    for k, link in path.facts.items()}

        try:
            groups, mapping_issue = choice["groups"], None
            try:
                rows = collect(groups)
            except Refusal as exc:
                if not groups or exc.code not in {"unknown_member", "reserved_member", "ambiguous_member",
                                                 "member_label_conflict", "shift_gap", "calendar_overlap"}:
                    raise
                # Retry only the in-memory projection. All scope restrictions and
                # source receipts stay fixed. A failed filter is never dropped.
                groups, mapping_issue = [], exc.wire()
                rows = collect(groups)
            point = aggregate.aggregate(d.model, rows, window, groups)
            if mapping_issue:
                point["partition_issue"] = mapping_issue
            endpoints[side] = point
            materials[side] = {"facts": rows, "clock": window, "groups": groups, "mapping_issue": mapping_issue}
        except Refusal as exc:
            if side != "reference":
                raise
            reference_issue = exc.wire()
    return endpoints, materials, reference_issue


def _bind_context(bound, context):
    q = bound.request
    if not isinstance(bound.definition, Scoped) and q.question and len(q.filters) > 1:
        trace = context.get("intent") or {}
        require(trace.get("schema") == 4, "missing_logic", "缺少本人确认的条件连接。")
        return planning.confirmed_conjunction(bound, trace["preview"]["execution"]["logic"])
    return bound


def demands(bound):
    return requirements(bound.definition.model, bound.request, bound.request.reference is not None,
                        discover=isinstance(bound.definition, Scoped), scope=contracts.coordinate(bound),
                        actual_pair="reference" in bound.windows)


def calculate(m: ModelRevision, options: AnalysisOptions, target: Json, reference: Json | None, *,
              disabled: list[str], needs: list[Json], offers=None, reference_issue: Json | None = None,
              replay=analyze) -> Json:
    receipts, proofs = contracts.discharge(m, needs, target, reference, reference_issue, offers)
    return replay(m, options, target, reference, disabled=tuple(disabled), needs=needs, receipts=receipts,
                  reference_issue=reference_issue, rollups=proofs)


def _scope(planned: Planned) -> str:
    b, choice = planned.bound, planned.choice
    scope = member_scope(b.request, b.definition.program) if isinstance(b.definition, Scoped) else planning.scope(b.request.filters)
    return digest([planned.release.row.id, choice["key"], scope,
                   {sid: v["domain"] for sid, v in choice["source"]["vector"].items()}])


async def store_analysis(s: AsyncSession, p: Principal, planned: Planned, dispatch: actions.Dispatch,
                         points: dict[str, Json], *, reference_issue: Json | None,
                         run_id: str | None, origin: Json | None = None) -> TallyRecord:
    q, rel = planned.bound.request, planned.release
    target = points["target"]
    ref = points.get("reference") or reference_of(rel, target, planned.bound.approval)
    disabled = planned.plan["context"]["disabled"]
    options = options_of(q)
    if target.get("axis_search"):
        options = options.model_copy(update={"groups": target["groups"]})
    result = await asyncio.to_thread(calculate, rel.d.model, options, target, ref,
                                     disabled=disabled, reference_issue=reference_issue,
                                     needs=planned.plan["needs"], offers=planned.choice["offers"])
    tier = decide_tier(missing_required=result["missing"], missing_expected=[
        c["operation"] for c in result["checks"] if c["state"] != "satisfied"
        and c["operation"] in q.preferred], unmatched=[], strict=True)
    body = {"plan": planned.plan, "request": q.wire(), "analysis": result, "origin": origin or {},
            "reference_issue": reference_issue, "disabled": disabled,
            "endpoints": {k: v["id"] for k, v in points.items()}, "approval": planned.bound.approval, "tier": tier}
    return actions.seal(s, p, rel, dispatch.row, kind="analysis", body=body,
                        parents=[v["id"] for v in points.values()], run_id=run_id)


async def fixed_points(s, p, plan, anchor):
    graph = await records.load(s, p, anchor)
    row = graph[anchor]
    q = plan.bound.request
    require(row.kind == "analysis" and row.release_id == q.release_id and isinstance(plan.release.d, Scoped)
            and row.body.get("plan"), "anchor_mismatch", "需要同一正式发布下的原始问数。")
    old = Request.model_validate(row.body["request"])
    require(old.model_copy(update={"question": "", "implementation": plan.choice["key"]}) == q,
            "anchor_mismatch", "固定观测不允许更改原有范围或分析目标。")
    await records.ensure_usable(s, graph, {"C01", *q.operations})
    points = {}
    for side, uid in row.body["endpoints"].items():
        data = graph[uid].body
        editions.check(data)
        require(data["vector"] == plan.choice["source"]["vector"] and data["endpoint"]["scope"] == _scope(plan),
                "anchor_drift", "授权范围或固定快照不同。")
        points[side] = data["endpoint"]
    return points, row.body.get("reference_issue")


async def execute(s: AsyncSession, p: Principal, q: Request, *, plan_id: str, key: str, purpose: str = "explore",
                  allow_partial: bool = False, run_id: str | None = None, origin: Json | None = None,
                  pins: dict[str, str] | None = None) -> str:
    intent = digest([q.wire(), purpose, plan_id, allow_partial, run_id, origin, pins])
    kind = (origin or {}).get("kind", "query")
    if prior := await actions.existing(s, p, kind, key, intent):
        return prior
    planned = await prepare(s, p, q, purpose=purpose, pins=pins)
    require(planned.plan["plan_id"] == plan_id, "stale_plan", "发布、输入、权限或快照发生变化，请重新预览。", status=409)
    rel, choice = planned.release, planned.choice
    require(not choice["missing"] or allow_partial, "partial_consent", "部分必需操作缺少材料，请确认是否只取可用结果。")
    selected = next(path for path in rel.d.binding.implementations if path.key == choice["key"])
    vector = choice["source"]["vector"]
    action = await actions.reserve(s, p, rel, kind=kind, purpose=purpose, key=key, intent=intent, vector=vector,
                                   budget={"queries": choice["queries"], "rows": q.row_budget, "timeout_s": q.timeout_s})
    async with actions.dispatch(s, p, action) as work:
        reference_issue = None
        if kind == "workflow" and origin.get("anchor"):
            points, issue = await fixed_points(s, p, planned, origin["anchor"])
            result = await store_analysis(s, p, planned, work, points, reference_issue=issue,
                                          run_id=run_id, origin=origin)
            work.finish(result, queries=0, rows=0)
            return result.id
        if isinstance(selected, Tables):
            links = rel.d.program.links() if isinstance(rel.d, Scoped) else selected.facts
            raw, receipts = await reader.read(s, links, vector, p, periods=planned.bound.periods.values(),
                                              row_budget=q.row_budget, timeout=q.timeout_s, action=action.id,
                                              attempt=action.attempt, meter=work,
                                              projection=rel.d.program.links(choice["projection"])
                                              if isinstance(rel.d, Scoped) else None)
            if isinstance(rel.d, Scoped):
                endpoints, materials, reference_issue = await asyncio.to_thread(
                    learn_completeness.compute, planned.bound, choice["groups"], raw)
                if choice["axes"]:
                    from ..tae.axes import select_axis
                    search, selected_points = await asyncio.to_thread(select_axis, rel.d, materials, endpoints, choice["axes"])
                    for side, point in selected_points.items():
                        endpoints[side] = point
                        materials[side]["groups"] = point["groups"]
                    endpoints["target"]["axis_search"] = search
            else:
                endpoints, materials, reference_issue = await asyncio.to_thread(_read_tables, planned, selected, raw)
            cost = {"queries": len(receipts), "rows": sum(r["row_count"] for r in receipts)}
        else:
            endpoints, receipts = await native.execute(s, planned.bound, selected, choice, p, action.id,
                                                       parent_run_id=run_id, meter=work)
            materials = {}
            cost = {"queries": sum(len(r["queries"]) for r in receipts),
                    "rows": sum(qr["row_count"] for r in receipts for qr in r["queries"])}
            require(cost["rows"] <= q.row_budget, "row_budget", "工作流实际返回行数超出批准范围。")
        await current_sources(s, p, vector)
        current = await authorize(s, p, q.release_id, purpose=purpose)
        require(current.head.generation == planned.plan["context"]["generation"], "approval_changed",
                "执行期间启用配置已改变，未提交本次观测。", status=409)
        if kind == "supplement":
            require(endpoints.keys() == origin["observations"].keys(), "different_endpoints",
                    "同版补证必须保留原始端点，不能增加或替换参照。")
        for side, ep in endpoints.items():
            if kind == "supplement":
                original = await records.original(s, origin["observations"][side])
                first = original.body["endpoint"]
                require(first["scope"] == _scope(planned) and first["window"] == ep["window"]
                        and first["parent"]["value"] == ep["parent"]["value"]
                        and first["parent"]["states"] == ep["parent"]["states"]
                        and first["coverage"] == ep["coverage"], "different_parent",
                        "同版补证未能重建原始观测，未将新材料并入原报。")
            uid = new_id()
            ep.update(id=uid, release=rel.row.id, kind="actual", scope=_scope(planned), side=side,
                      coordinate={"execution": action.id, "attempt": action.attempt, "path": choice["key"],
                                  "side": side, "output": rel.d.model.output, "cell": "parent"})
            body = {"vector": vector, "path": choice["key"], "endpoint": ep, "request": q.wire(),
                    "plan_id": plan_id, "origin": origin or {}}
            if isinstance(rel.d, Scoped):
                context = planned.plan["context"]
                body["binding"] = {k: context[k] for k in ("intent", "obligations") if k in context}
                body["binding"]["projection"] = choice["projection"]
            elif q.question:
                body["binding"] = {"intent": planned.plan["context"]["intent"]}
            if isinstance(selected, Tables):
                body["receipts"] = receipts
            else:
                wf = next(r for r in receipts if r["side"] == side)
                body.update(workflow=wf, receipts=wf["queries"])
            inherited = [origin["observations"][side]] if kind == "supplement" else []
            actions.seal(s, p, rel, action, kind="observation", body=body, parents=inherited, uid=uid,
                         material=materials.get(side), run_id=run_id)
        result = await store_analysis(s, p, planned, work, endpoints, reference_issue=reference_issue,
                                      run_id=run_id, origin=origin)
        work.finish(result, **cost)
    return result.id


async def verify(s: AsyncSession, p: Principal, uid: str, *, active_run: str | None = None) -> Json:
    """No SQL reruns. Rebuild states from retained effective facts, then check frozen method output."""
    graph = await records.load(s, p, uid, active_run=active_run)
    row = graph[uid]
    rel = await authorize(s, p, row.release_id, historical=True)
    require(row.kind in {"analysis", "observation"}, "not_observation", "请选择原始观测或分析。")
    try:
        return await _replay(s, row, graph, rel)
    except (KeyError, IndexError, TypeError, AttributeError, ValidationError) as exc:
        raise Refusal("contract_drift", "封存的请求、计划或复核材料不完整，无法核验原件。") from exc


async def _replay(s: AsyncSession, row: TallyRecord, graph: dict[str, TallyRecord], rel: Release) -> Json:
    data = row.body
    scoped = isinstance(rel.d, Scoped)
    editions.check(data)
    require(data.get("scoped", False) is scoped, "method_unavailable", "分析方法与发布格式不符。", status=409)
    request = Request.model_validate(data["request"])
    verified = []
    for record in graph.values():
        if record.kind != "observation":
            continue
        editions.check(record.body)
        require(record.body.get("scoped", False) is scoped, "method_unavailable", "观测方法与发布格式不符。", status=409)
        q = Request.model_validate(record.body["request"])
        verification.observation(record, rel, q)
        bound = planning.bind(rel.d, q, record.purpose)
        point = record.body["endpoint"]
        path = next((f for f in rel.d.binding.implementations if f.key == record.body["path"]), None)
        require(path and point["window"] == bound.windows.get(point["side"])
                and isinstance(path, Tables) == (not record.body.get("workflow")),
                "coordinate_drift", "原始观测的期间或路径与发布定义不符。")
        if not scoped and "binding" in record.body:
            binding = record.body["binding"]
            require(isinstance(binding, dict) and set(binding) == {"intent"},
                    "intent_drift", "手工定义的问数回执不完整。")
            verification.reading(rel, q, binding, actor_id=record.actor_id)
        if record.body.get("workflow"):
            receipt = record.body["workflow"]
            require(receipt["action_id"] == record.action_id and receipt["side"] == point["side"]
                    and receipt["inputs"] == planning.workflow_inputs(path, bound.periods[point["side"]], q.filters)
                    and number(receipt["metric"]["value"]) / path.divisor == number(point["parent"]["value"]),
                    "workflow_mismatch", "原生标量与观测不一致。")
        else:
            original = await records.materials(s, record)
            if scoped:
                binding = record.body.get("binding", {})
                require(learn_completeness.query_obligations(rel.d, q) == binding.get("obligations"),
                        "obligation_drift", "原件求值条件或适用输入不一致。")
                expected = rel.d.program.links(binding["projection"])
                require(all(set(item["row"]) == set(reader.columns(expected[name]))
                            for name, records_read in original["raw"].items() for item in records_read),
                        "projection_drift", "实收字段不符合原定投影。")
                verification.reading(rel, q, binding, actor_id=record.actor_id)
                if row.kind == "analysis":
                    require(member_scope(q, rel.d.program) == member_scope(request, rel.d.program),
                            "logic_drift", "分析和实际观测的逻辑范围不一致。")
                rebuilt = await asyncio.to_thread(learn_completeness.replay, rel.d, q, original, bound.windows[point["side"]],
                                                  {r["query_id"]: r for r in record.body["receipts"]})
            else:
                rebuilt = await asyncio.to_thread(aggregate.aggregate, rel.d.model, original["facts"],
                                                   original["clock"], original.get("groups", point["groups"]))
            if original.get("mapping_issue"):
                rebuilt["partition_issue"] = original["mapping_issue"]
            require(all(point.get(k) == v for k, v in rebuilt.items())
                    and point.get("partition_issue") == rebuilt.get("partition_issue"),
                    "state_mismatch", "有效事实与封存状态不符。")
            await asyncio.to_thread(verification.retained_facts, path, bound, record.body, original)
        verified.append({"id": record.id, "coordinate": point["coordinate"], "verified": True})
    sections = ["identity", "source_coordinates", "values", "coverage"]
    details = {}
    if row.kind == "analysis":
        result = data["analysis"]
        replay = METHODS.get(result["edition"])
        require(replay, "method_unavailable", "历史方法未安装，只能查看原件。")
        bound = planning.bind(rel.d, request, row.purpose)
        action = await s.get(TallyAction, row.action_id)
        points = verification.analysis_inputs(row, action, graph, bound)
        frozen = data.get("plan")
        if frozen and not scoped and request.question and len(request.filters) > 1:
            verification.reading(rel, request, frozen["context"], actor_id=row.actor_id)
            bound = _bind_context(bound, frozen["context"])
        needs = demands(bound)
        choice = None
        if frozen:
            metadata = {c["key"]: c["source"] for c in frozen["choices"]}
            rebuilt_plan = planning.plan(bound, needs, metadata, context=frozen["context"])
            require(rebuilt_plan == frozen and frozen["selected"], "contract_drift", "原始问题、材料需求或实现选择无法复现。")
            verification.plan_context(rel, action, data, request)
            planned = Planned(rel, bound, rebuilt_plan)
            choice = planned.choice
            require(governance.pin_metadata(choice["source"]) == rel.row.manifest["contracts"]["paths"][choice["key"]],
                    "binding_drift", "选定路径与当时批准的来源不符。")
            scope = _scope(planned)
            for side, key in data["endpoints"].items():
                verification.link(row, graph[key], side, choice, scope)
        elif not scoped:
            require(all(planning.scope(Request.model_validate(graph[k].body["request"]).filters)
                        == planning.scope(request.filters) for k in data["endpoints"].values()),
                    "logic_drift", "沿用观测的筛选与分析范围不一致。")
        search = points["target"].get("axis_search")
        if search and choice:
            from ..tae.axes import select_axis
            materials = {side: await records.materials(s, graph[k]) for side, k in data["endpoints"].items()}
            ranking, _ = await asyncio.to_thread(select_axis, rel.d, materials, points, choice["axes"])
            expected = (data.get("plan") or {}).get("context", {}).get("axis_method")
            require(ranking == search and (not expected or expected == editions.AXIS_METHOD),
                    "axis_drift", "分析轴选择未能复现。")
        ref = points.get("reference") or reference_of(rel, points["target"], data["approval"])
        options = options_of(request)
        groups = points["target"]["groups"]
        if (choice and search) or (not choice and len(groups) == 1 and any(
                n["rank"] and groups[0] in n["alternatives"] for n in needs)):
            options = options.model_copy(update={"groups": groups})
        require(options.wire() == result["options"], "analysis_mismatch", "分析选项与原始请求或选定分组不符。")
        replayed = await asyncio.to_thread(calculate, rel.d.model, options,
                                           points["target"], ref, disabled=data["disabled"],
                                           reference_issue=data.get("reference_issue"), replay=replay,
                                           needs=needs, offers=choice and choice["offers"])
        require(replayed["comparison"] == result["comparison"] and replayed["views"] == result["views"],
                "value_mismatch", "原始比较或分项数值未能复现。")
        require(replayed["claims"] == result["claims"], "claim_mismatch", "声明内容、适用范围或结论边界不同。")
        require(replayed == result, "analysis_mismatch", "所需材料、操作条件或缺口与封存分析不一致。")
        missing_expected = [c["operation"] for c in replayed["checks"] if c["state"] != "satisfied"
                            and c["operation"] in request.preferred]
        tier = decide_tier(missing_required=replayed["missing"], missing_expected=missing_expected,
                           unmatched=[], strict=True)
        require(tier == data["tier"], "tier_mismatch", "原始出具等级与当次材料不符。")
        sections.extend(["operations", "claims", "limits", "issuance"])
        details["levels"] = verification.levels(request, scoped=scoped, planned=bool(frozen), analysis=replayed,
                                                tier=tier, missing_expected=missing_expected,
                                                confirmed=bool(frozen and frozen["context"].get("intent")))
    return {"id": row.id, "verified": True, "endpoints": verified, "edition": data["method_manifest"]["edition"],
            "method_fingerprint": data["method_manifest"]["fingerprint"], "checks": sections,
            "scope": "sealed_effective_facts", "notices": await records.notices(s, graph), **details}
