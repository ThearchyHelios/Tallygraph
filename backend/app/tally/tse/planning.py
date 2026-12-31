"""TSE bind → host supplies TAE requirements → plan. Pure, including candidate rejection."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta

from ..contracts import Constraint, Json, Period, condition, digest, require
from .request import Request, tree
from ..tsm.binding import Definition, Tables, Workflow
from ..tsm.predicates import conjunction, literals, member_filter
from ..v2_contracts import DefinitionGraph, MetricDagBundle
from .materials import negotiate
from .calendar import resolve


def v2_source_requirements(graph: DefinitionGraph | MetricDagBundle) -> dict[str, str | None]:
    """The host must authorize and pin proof sources as well as the facts they attest."""
    if isinstance(graph, MetricDagBundle):
        return composite_source_requirements(graph)
    bindings = [graph.binding.facts[fid] for fid in sorted(graph.facts)]
    sources = [(ref.source_id, ref.snapshot_id) for ref in [*bindings, *graph.assurance.effective_rosters()]]
    sources.extend((ctrl.source_id, None) for ctrl in graph.assurance.batch_controls)
    sources.extend((edge.to_source_id, edge.snapshot_id) for _, edge in sorted(graph.binding.relations.items()))
    return _unify_sources(sources)


def composite_source_requirements(bundle: MetricDagBundle) -> dict[str, str | None]:
    """Resolve one snapshot per source before opening any dependency's read transaction."""
    releases = [bundle.resolved_releases[rid] for rid in bundle.topological_releases]
    releases.append(bundle.parent_release)
    return _unify_sources(pair for rel in releases for pair in v2_source_requirements(rel.definition).items())


def _unify_sources(sources):
    pins = {}
    for sid, fixed in sources:
        if fixed and pins.get(sid):
            require(pins[sid] == fixed, "version_conflict", "同一来源不能混用不同快照。")
        pins[sid] = fixed or pins.get(sid)
    return pins


def scope(filters: list[Constraint]) -> list[Json]:
    return sorted(({"dimension": c.dimension, "op": c.op, "members": sorted(set(c.members))}
                   for c in filters), key=lambda item: (item["dimension"], item["op"], item["members"]))


@dataclass(frozen=True)
class Bound:
    definition: Definition
    request: Request
    purpose: str
    periods: dict[str, Period]
    windows: dict[str, Json]
    approval: Json | None
    confirmed_scope: Json | None = None


def confirmed_conjunction(bound: Bound, logic) -> Bound:
    """Retain the confirmed connective for material coordinates only. Never change the source request."""
    q = bound.request
    expected = conjunction(list(range(len(q.filters))))
    require(q.question and not hasattr(bound.definition, "program")
            and getattr(q, "logic", None) is None and len(q.filters) >= 2
            and digest(logic) == digest(expected), "unsupported_logic",
            "该手工定义只能原序执行已明确的共同限定。")
    return replace(bound, confirmed_scope=expected)


def bind(d: Definition, q: Request, purpose: str) -> Bound:
    m, b = d.model, d.binding
    require(purpose in b.uses, "use_denied", "该版本尚未批准用于此次操作。", status=403)
    require(not q.implementation or any(p.key == q.implementation for p in b.implementations),
            "unknown_implementation", "所选路径不属于这一次发布。")
    require(set(q.groups) <= m.dimensions.keys() and all(f.dimension in m.dimensions for f in q.filters),
            "unknown_role", "该版本没有对应的角色或维度。请明确业务范围。")
    if hasattr(d, "program"):
        require(d.program.domains, "untyped_release", "旧学习发布缺少类型约定。请从原定义修订并重新试算。")
        for atom in member_filter(q.filters, tree(q), program=d.program).terms:
            literals(atom, atom.domain)
    else:
        require(getattr(q, "logic", None) is None, "unsupported_logic", "该历史格式不能承载条件树。")
    for key, dim in m.dimensions.items():
        selected = [set(f.members) for f in q.filters if f.dimension == key and f.op == "in"]
        excluded = {k for f in q.filters if f.dimension == key and f.op == "exclude" for k in f.members}
        require(not dim.required_filter or selected, "missing_scope", f"请先指定{dim.label}。")
        if selected and not hasattr(d, "program") and getattr(q, "logic", None) is None:
            require(set.intersection(*selected) - excluded, "empty_scope", f"{dim.label}的条件互相冲突。")
    ref = q.reference
    periods = {"target": q.period}
    approval = None
    if ref and ref.kind == "actual":
        period = q.period.previous() if ref.previous else ref.period
        require(period and period != q.period, "same_period", "请选择不同的实际参照期间。")
        periods["reference"] = period
    elif ref:
        approved = b.references.get(ref.approved_id)
        require(approved and approved.kind == ref.kind, "unknown_reference", "参照未获本次发布批准。")
        require(approved.period == q.period and scope(approved.filters) == scope(q.filters),
                "reference_scope", "所选参照的期间或适用范围与本次请求不一致。")
        require(not q.as_of or not approved.generated_at or approved.generated_at <= q.as_of,
                "future_reference", "参照产生时间晚于本次可见时点。")
        approval = {"id": ref.approved_id, **approved.wire()}
    if b.valid:
        require(all(b.valid.start <= p.start and p.end <= b.valid.end for p in periods.values()),
                "invalid_period", "有期间超出该绑定的适用范围。")
    return Bound(d, q, purpose, periods, {k: resolve(p, b.calendar) for k, p in periods.items()}, approval)


def workflow_inputs(path: Workflow, period: Period, filters: list[Constraint]) -> Json:
    require(path.end_input or period.days == 1, "daily_only", "该工作流只接受单个业务日。")
    inputs = {**path.inputs, path.start_input: period.start.isoformat()}
    if path.end_input:
        inputs[path.end_input] = (period.end - timedelta(days=int(path.end_inclusive))).isoformat()
    for f in filters:
        param = path.filters.get(f.dimension)
        require(param and param not in inputs and f.op == "in" and len(f.members) == 1,
                "filter_unbound", "工作流无法完整承接这项筛选。")
        inputs[param] = f.members[0]
    return inputs


def _select(bound, path, source, roles):
    """Carry the exact authorized read set to dispatch and reproduce it on plan replay."""
    from .reader import columns

    if hasattr(bound.definition, "program"):
        links = bound.definition.program.links(roles)
    else:
        links = {}
        for k, link in path.facts.items():
            required = set(roles) | bound.definition.model.facts[k].population.keys()
            links[k] = link.model_copy(update={"roles": {r: v for r, v in link.roles.items() if r in required}})
    vector = {}
    for sid, meta in source["vector"].items():
        branches = {k: link for k, link in links.items() if link.source_id == sid}
        selection = {"periods": [period.wire() for period in bound.periods.values()],
                     "roles": {k: sorted(v.roles) for k, v in branches.items()},
                     "columns": {k: digest(columns(v)) for k, v in branches.items()}}
        vector[sid] = {**meta, "selection": selection}
    return {**source, "vector": vector}


def candidate(bound: Bound, path: Tables | Workflow, needs: list[Json], source: Json,
              disabled: tuple[str, ...] = ()) -> Json:
    from ..contracts import Refusal

    q = bound.request
    checks, routes = [], []
    error = source.get("error")
    inputs = {}
    if q.implementation and q.implementation != path.key:
        error = "请求已固定其他实现。"
    elif q.source_ids and not set(source.get("vector", {})) <= set(q.source_ids):
        error = "该路径需要使用已选范围以外的数据源，未获准读取。"
    elif isinstance(path, Workflow):
        try:
            require(not q.as_of, "unsupported_as_of", "固定工作流不支持指定知识时点。")
            inputs = {k: workflow_inputs(path, p, q.filters) for k, p in bound.periods.items()}
        except Refusal as exc:
            error = exc.message
    else:
        if q.as_of and not all(link.known_at for link in path.facts.values()):
            error = "部分来源没有知识时点，无法按指定时点复原。"
    for side in bound.periods:
        for fact in path.facts if isinstance(path, Tables) else ["workflow"]:
            for index, f in enumerate(q.filters):
                field = path.filters.get(f.dimension) if isinstance(path, Workflow) else (
                    f.dimension if f.dimension in path.facts[fact].roles else None)
                if not field:
                    error = "有必需条件无法落实到所有基础量，已停止该路径。"
                routes.append({"side": side, "fact": fact, "constraint": f.wire(),
                               **({"leaf": index, "logic": tree(q)} if hasattr(bound.definition, "program") else {}), "applied_to": field,
                               "stage": "input" if isinstance(path, Workflow) else "effective_member"})
            if isinstance(path, Tables):
                for role, members in bound.definition.model.facts[fact].population.items():
                    routes.append({"side": side, "fact": fact, "constraint": {"dimension": role, "members": members,
                                   "op": "in"}, "applied_to": role, "stage": "fixed_population"})
    cost = source.get("queries", 0)
    if cost > q.query_budget:
        error = "所需查询数超过本次预算。"
    offers, groups, axes = negotiate(bound, path, needs, disabled, error)
    projection = sorted({*groups, *axes, *(f.dimension for f in q.filters)})
    if isinstance(path, Tables) and not error and source.get("vector"):
        source = _select(bound, path, source, projection)
    for need in needs:
        op = need["operation"]
        problem = offers[op]["issue"]
        checks.append(condition(op, "path_materials", "violated" if problem else "unknown",
                                problem or "定义可满足，须用实际执行和原件验证。", subject=path.key,
                                limit="未通过前不出具该项声明"))
    problems = {c["operation"] for c in checks if c["state"] == "violated"}
    missing = [n["operation"] for n in needs if n["operation"] in problems and n["required"]]
    return {"key": path.key, "kind": path.kind, "can_read": all(not n["access"] or n["operation"] not in problems for n in needs),
            "missing": missing, "checks": checks, "routes": routes, "inputs": inputs,
            "offers": offers, "groups": groups, "axes": axes,
            "projection": projection, "source": source, "queries": cost}


def plan(bound: Bound, needs: list[Json], metadata: dict[str, Json], *, context: Json) -> Json:
    disabled = tuple(context.get("disabled", []))
    choices = [candidate(bound, p, needs, metadata[p.key], disabled) for p in bound.definition.binding.implementations]
    ranked = sorted((c for c in choices if c["can_read"]),
                    key=lambda c: (len(c["missing"]), sum(s["state"] == "violated" for s in c["checks"]),
                                   c["queries"]))
    choice = ranked[0] if ranked else None
    plan_data = {"context": context, "purpose": bound.purpose, "request": bound.request.wire(),
                 "windows": bound.windows, "reference": bound.approval, "needs": needs, "choices": choices,
                 "selected": choice["key"] if choice else None,
                 "status": "blocked" if not choice else "partial" if choice["missing"] else "ready",
                 "steps": ["authorize", "pin_sources", "eligible_revisions", "resolve_facts",
                           "calendar", "scope", "aggregate_per_fact", "align", "evaluate", "seal"]
                 if choice and choice["kind"] == "tables" else ["authorize", "pin_publication", "execute_card", "seal"]}
    return {"plan_id": digest(plan_data), **plan_data}
