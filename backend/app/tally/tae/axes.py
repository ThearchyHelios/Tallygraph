"""Compare eligible disjoint partitions of one fixed observation pair."""
from __future__ import annotations

from ..contracts import Refusal, digest, exact, number, require
from ..tse import qualified
from ..tsm.metrics import references, verified_bundle
from ..v2_contracts import AxisCandidate, AxisDiscoveryResult, AxisRejection, DefinitionGraph, MetricDagBundle
from .contributions import contributions


def select_axis(d, materials, endpoints, candidates):
    ranking, rejected, best = [], [], None
    for key in candidates:
        dim = d.model.dimensions[key]
        try:
            require(set(materials) == {"target", "reference"}, "no_pair", "缺少一侧完整的实际观测。")
            points = {}
            for side, data in materials.items():
                proof = endpoints[side]["coverage"]["base"]["obligation"]
                rows = data["facts"]["base"]
                point = qualified.reduce(d, data["clock"], rows, proof, [key])
                if problem := point.get("partition_issue"):
                    raise Refusal(problem["code"], problem["message"])
                points[side] = point
            table = contributions(d.model, points["reference"], points["target"], ratio=bool(d.model.ratio))
            values = [abs(number(r["net"])) for r in table["rows"]]
            require(len(values) > 1 and sum(values), "no_contrast", "无可区分的成员贡献。")
            # Share of absolute movement concentrated in the leading member. No causal interpretation.
            score = max(values) / sum(values)
            ranking.append({"axis": key, "label": dim.label, "members": len(values),
                            "concentration": exact(score), "method": table["method"]})
            if not best or score > best[0]:
                best = (score, key, points)
        except Refusal as exc:
            rejected.append({"axis": key, "label": dim.label, "reason": exc.message})
    return {"selected": best[1] if best else None, "candidates": ranking, "rejected": rejected,
            "criterion": "两期均可还原，按最大成员占绝对贡献总量的比例排序，仅用作调查线索。"}, best[2] if best else {}


def _binding_path(graph: DefinitionGraph, fid: str, term_id: str):
    """Return a private equality witness, never the physical path in the public result."""
    fact = graph.binding.facts[fid]
    if term_id in fact.term_columns:
        return ("direct_fact", "static", "fact_day", [fact.source_id, fact.table, fact.term_columns[term_id]])
    for edge in graph.binding.relations.values():
        if edge.from_fact != fid or term_id not in edge.exposed_terms:
            continue
        require(edge.cardinality in ("1:1", "N:1"), "fanout_relation", "一对多或多对多关联不能证明互斥分区。")
        origin = "static_relation" if edge.temporal_mode == "static" else "temporal_relation"
        path = edge.model_dump(mode="json", exclude={"edge_id", "exposed_terms", "physical_types"})
        path["join_keys"].sort()
        return (origin, edge.temporal_mode, edge.temporal_anchor, [path, edge.exposed_terms[term_id]])
    return None


def _fact_key(graph: DefinitionGraph, fid: str, composite: bool) -> str:
    if not composite:
        return fid
    # Object and fact IDs may themselves contain dots, and independent
    # releases often use the same local fact ID.
    return "fact_" + digest([graph.object_id, fid])[:24]


def discover_axes(graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None) -> AxisDiscoveryResult:
    """Intersect authorized logical roles before deduplicating identical binding paths."""
    graphs = [graph]
    if bundle:
        bundle = verified_bundle(graph, bundle)
        graphs += [bundle.resolved_releases[k].definition for k in bundle.topological_releases]
    facts = [(g, fid) for g in graphs for fid in sorted(g.facts)]
    required = [_fact_key(g, fid, len(graphs) > 1) for g, fid in facts]
    candidates, rejected, seen = [], [], set()
    terms = sorted({key for g in graphs for key in g.glossary.terms})
    for key in terms:
        try:
            declarations = [g.glossary.terms[key] for g in graphs if key in g.glossary.terms]
            require(all(term.kind == "dimension" for term in declarations),
                    "not_dimension", "词条未获准作为分组维度。")
            require(not references(graph) or bundle, "unresolved_metric", "缺少完整指标依赖，无法证明公共维度。")
            require(all("C02" in g.policy.allowed for g in graphs), "policy_disabled", "发布策略未开放分组。")
            require(facts and not any(g.scalar_only for g in graphs), "missing_on_fact", "固定标量无法分组。")
            require(len({(term.value_kind, term.unit) for term in declarations}) == 1,
                    "identity_mismatch", "各事实的成员类型或单位不一致。")
            paths = [_binding_path(g, fid, key) for g, fid in facts]
            require(all(paths) and all(key in g.glossary.terms for g, _ in facts),
                    "missing_on_fact", "维度未在每个所需事实上绑定。")
            temporal = {(mode, anchor) for _, mode, anchor, _ in paths if mode != "static"}
            require(len(temporal) <= 1, "temporal_mismatch", "维度的时态关系或时间锚点不一致。")
            mode, anchor = next(iter(temporal), ("static", "fact_day"))
            origin = "temporal_relation" if temporal else (
                "static_relation" if any(p[0] == "static_relation" for p in paths) else "direct_fact")
            term = declarations[0]
            # An alias must resolve identically on *every* fact, including
            # the ordered join-key pairs, role and temporal membership rules.
            signature = digest([term.value_kind, term.unit, list(zip(required, paths, strict=True))])
            require(signature not in seen, "duplicate_alias", "已有相同成员身份和角色路径的维度。")
            require(len(required) <= 32, "axis_budget", "维度覆盖的事实数超过证明上限。")
            seen.add(signature)
            candidates.append(AxisCandidate(term_id=key, label=term.display_name, origin=origin,
                                            temporal_mode=mode, temporal_anchor=anchor,
                                            identity_signature=signature, fact_coverage=required))
        except Refusal as exc:
            rejected.append(AxisRejection(term_id=key, code=exc.code, reason=exc.message))
    require(len(required) <= 64 and len(candidates) <= 64 and len(rejected) <= 128,
            "axis_budget", "完整维度或排除说明超过证明容量。")
    candidates.sort(key=lambda a: (a.origin != "direct_fact", a.origin == "temporal_relation", a.term_id))
    return AxisDiscoveryResult(required_facts=required, common_axes=candidates, rejected_axes=rejected,
                               selected_axis=candidates[0].term_id if candidates else None,
                               criterion="各事实共同可用且无扇出，优先直接绑定，再按静态、时态和词条顺序选择。")


class DefaultAxisDiscoverer:
    discover_axes = staticmethod(discover_axes)
