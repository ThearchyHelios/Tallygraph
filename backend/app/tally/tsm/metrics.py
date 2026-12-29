"""Pinned cross-release dependencies and replacement boundaries for formula analysis."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from pydantic import ValidationError

from ..contracts import Json, Member, Refusal, digest, require
from ..v2_contracts.phase3_planning import (
    LinkedPlayerGroup, MetricDagBundle, _MAX_METRIC_DAG_DEPTH, _MAX_METRIC_RELEASES, _metric_dag_digest,
)
from ..v2_contracts.tsm_ir import DefinitionGraph, ReleaseWrapperV2


def references(graph: DefinitionGraph) -> dict[str, str]:
    return {k: n.metric_ref.release_id for k, n in graph.formulas.items() if n.op == "metric_ref"}


def _invalid_dag(exc: ValidationError) -> Refusal:
    # Never expose pydantic's copy of a release, manifest or physical binding.
    message = exc.errors(include_input=False)[0]["msg"]
    if "单位" in message or "量纲" in message:
        return Refusal("unit_mismatch", "跨指标计算的量纲或单位不一致。")
    return Refusal("invalid_metric_dag", "指标依赖、发布清单或定义图摘要未通过核验。")


def verified_bundle(graph: DefinitionGraph, bundle: MetricDagBundle) -> MetricDagBundle:
    """Recheck a mutable wire bundle before consuming its resolved authority."""
    try:
        checked = MetricDagBundle.model_validate(bundle.wire())
    except ValidationError as exc:
        raise _invalid_dag(exc) from None
    require(checked.parent_release.definition == graph, "release_mismatch", "指标依赖与父口径不一致。")
    require(checked.linked_player_groups == linked_player_groups(graph, checked),
            "player_mismatch", "联动因子分组与固定发布的共享基础量不符。")
    return checked


def _footprints(graph: DefinitionGraph, children: dict[str, frozenset[str]], prefix: str = ""):
    nodes = {}
    for key in graph.topological_order():
        if graph.scalar_only:
            nodes[key] = frozenset([prefix[:-1] if prefix else key])
        elif key in graph.operands:
            nodes[key] = frozenset([prefix + key])
        else:
            node = graph.formulas[key]
            if node.op == "metric_ref":
                rid = node.metric_ref.release_id
                nodes[key] = children.get(rid, frozenset([rid]))
            else:
                nodes[key] = frozenset().union(*(nodes[c] for c in node.inputs))
    return nodes


def factor_dependencies(graph: DefinitionGraph, bundle: MetricDagBundle | None = None) -> dict[str, frozenset[str]]:
    """Primitive footprint per node. A release-local operand never aliases another release's operand.

    Unexpanded references and workflow scalars are atomic release identities. A
    diamond shares the same qualified leaf keys along every path to the root.
    """
    children = {}
    if bundle is not None:
        require(bundle.parent_release.definition == graph, "release_mismatch", "指标依赖与父口径不一致。")
        for rid in bundle.topological_releases:
            g = bundle.resolved_releases[rid].definition
            children[rid] = _footprints(g, children, rid + ":")[g.output]
    return _footprints(graph, children)


def linked_player_groups(graph: DefinitionGraph, bundle: MetricDagBundle | None = None, *,
                         players: Iterable[str] | None = None,
                         underlying: bool = False,
                         explicit: Iterable[LinkedPlayerGroup] = ()) -> list[LinkedPlayerGroup]:
    """Connected components of shared primitives and any declared atomic constraints."""
    top = graph.formulas.get(graph.output)
    footprints = factor_dependencies(graph, bundle)
    if underlying:
        footprints = {k: frozenset([k]) for k in footprints[graph.output]}
    if players is None:
        players = footprints if underlying else top.inputs if top else ()
    names = set(players)
    names = {k for k in names if footprints.get(k)}
    edges = {k: set() for k in names}
    constraints = list(explicit)
    # The frozen dependency digest excludes the mutable group list. Only the
    # graph and intentional, call-local constraints can determine components.
    for group in constraints:
        members = set(group.member_nodes)
        require(members <= names, "player_mismatch", "联动替换组必须由当前直接因子组成。")
        for k in members:
            edges[k].update(members)
    for k in names:
        edges[k].update(j for j in names if footprints[k] & footprints[j])

    result = []
    while names:
        component = set()
        stack = [min(names)]
        while stack:
            k = stack.pop()
            if k not in component:
                component.add(k)
                stack.extend(edges[k] - component)
        names -= component
        if len(component) < 2:
            continue
        members = sorted(component)
        counts = Counter(p for k in members for p in footprints[k])
        shared = sorted(p for p, count in counts.items() if count > 1)
        require(len(shared) <= 32 and len(members) <= 16, "formula_budget", "联动因子或共享基础量超过上限。")
        declared = next((g for g in constraints if set(g.member_nodes) == component), None)
        result.append(LinkedPlayerGroup(
            group_id=declared.group_id if declared else "linked_" + digest([members, shared])[:20],
            member_nodes=members, shared_primitives=shared,
            reason=declared.reason if declared else "直接因子共用基础量，须同时替换。",
        ))
    return result


def _release(raw: ReleaseWrapperV2) -> ReleaseWrapperV2:
    try:
        return ReleaseWrapperV2.model_validate(raw.wire())
    except ValidationError as exc:
        raise _invalid_dag(exc) from None


def resolve_dag(parent: ReleaseWrapperV2, releases: dict[Member, ReleaseWrapperV2], *,
                release_manifests: dict[Member, Json] | None = None) -> MetricDagBundle:
    """Walk only the pinned closure. Check every incoming edge, including reused children."""
    parent = _release(parent)
    resolved: dict[str, ReleaseWrapperV2] = {}
    objects = {parent.definition.object_id}
    visiting = set()
    heights: dict[str, int] = {}
    order = []

    def visit(owner: ReleaseWrapperV2, depth: int) -> int:
        rid = owner.release_id
        require(depth <= _MAX_METRIC_DAG_DEPTH, "metric_depth", "跨指标依赖深度超过上限。")
        require(rid not in visiting, "metric_cycle", "跨指标发布存在循环引用。")
        if rid in heights:
            return heights[rid]
        visiting.add(rid)
        graph = owner.definition
        height = 0
        for key, child_id in sorted(references(graph).items()):
            require(child_id not in visiting, "metric_cycle", "跨指标发布存在循环引用。")
            pin = graph.formulas[key].metric_ref
            if child_id not in resolved:
                require(child_id in releases, "missing_metric", "缺少固定版本的依赖发布。")
                require(len(resolved) < _MAX_METRIC_RELEASES, "metric_budget", "跨指标依赖发布数超过上限。")
                child = _release(releases[child_id])
                require(child.definition.object_id not in objects, "metric_cycle", "同一指标对象存在循环或多个版本。")
                objects.add(child.definition.object_id)
                resolved[child_id] = child
            child = resolved[child_id]
            g = child.definition
            require((child.release_id, g.object_id, child.version, child.fingerprint) ==
                    (pin.release_id, pin.object_id, pin.version, pin.fingerprint),
                    "release_mismatch", "依赖发布与固定身份、版本或指纹不一致。")
            require(child.space_id == g.space_id == parent.space_id, "workspace_mismatch", "不能跨工作空间引用指标。")
            require(g.binding.calendar == graph.binding.calendar, "calendar_mismatch", "跨指标业务日历不一致。")
            if graph.lifecycle == "published":
                require(g.lifecycle == "published", "unpublished_metric", "已发布指标不能引用草稿。")
                require(g.assurance.minimum_publish_level >= graph.assurance.minimum_publish_level,
                        "insufficient_assurance", "依赖指标的发布完整性门槛不足。")
            height = max(height, 1 + visit(child, depth + 1))
            require(height + depth <= _MAX_METRIC_DAG_DEPTH, "metric_depth", "跨指标依赖深度超过上限。")
        visiting.remove(rid)
        heights[rid] = height
        if rid != parent.release_id:
            order.append(rid)
        return height

    visit(parent, 0)
    # The frozen contract owns the manifest/definition seals and dimensional
    # algebra, including compound units invisible in human-readable labels.
    try:
        bundle = MetricDagBundle(
            parent_release=parent, resolved_releases=resolved, topological_releases=order,
            release_manifests=release_manifests or {}, dependency_digest=_metric_dag_digest(parent, resolved, order),
        )
    except ValidationError as exc:
        raise _invalid_dag(exc) from None
    groups = linked_player_groups(parent.definition, bundle)
    if groups:
        bundle = MetricDagBundle.model_validate({**bundle.wire(), "linked_player_groups": groups})
    return bundle


class DefaultMetricDagResolver:
    resolve_dag = staticmethod(resolve_dag)
