"""Read-only analysis side of the first handshake. No query or run dependencies."""
from __future__ import annotations

from datetime import UTC, date, datetime

from ..contracts import AnalysisOptions, Json, Period, Refusal, digest, exact, number, require
from ..tsm.capabilities import dependencies
from ..tsm.evaluation import Model, additive, checked_unit, dimensions, evaluate, measures, ratio_of
from ..tsm.identity import execution_coordinates
from ..tsm.metrics import references, verified_bundle
from ..v2_contracts import (
    CompositeExecutionResultV3, DefinitionGraph, ExecutionRequestV2, ExecutionResultV2, FactAssuranceProof,
    ReleaseWrapperV2, local_fact_subgraph,
)

MATERIALS = {
    "C01": ["精确原值", "合法执行坐标"],
    "C02": ["分组结果", "成员身份"],
    "C03": ["可合并状态", "汇总方向"],
    "C04": ["两端原值", "口径和业务窗", "同一总体"],
    "C05": ["可加贡献", "两期父量", "计入键分区"],
    "C06": ["两期分子和分母", "原公式定义域", "成员覆盖"],
    "C07": ["有序公式", "原始输入", "混合求值域"],
    "C08": ["稳定联合格", "支持度", "重叠核算"],
    "C09": ["主体和窗口", "批准假设", "独立取证动作"],
    "C10": ["两套口径", "输入共同域", "交叉求值授权"],
}

# Each recipe describes a material shape. The planner has no method table.
_RECIPES = {
    "C01": ("value",),
    "C02": ("value", "cells"),
    "C03": ("states", "cells", "partition", "merge"),
    "C04": ("value", "comparison"),
    "C05": ("comparison", "actual", "states", "cells", "partition"),
    "C06": ("comparison", "actual", "states", "cells", "partition"),
    "C07": ("comparison", "actual", "states"),
    "C08": ("comparison", "actual", "states", "cells", "partition", "joint"),
    "C09": ("investigation",),
    "C10": ("version",),
}


def contribution(model):
    return "C06" if ratio_of(model) else "C05" if additive(model, model.output) else None


def requirements(model: Model, options: AnalysisOptions, comparing: bool, *,
                 discover=False, scope=None, actual_pair=False) -> list[Json]:
    roots = {"C01", *options.operations}
    if comparing:
        roots.add("C04")
    if options.groups:
        roots.add("C02")
    requested = roots.union(options.preferred)
    required = set().union(*(dependencies(model, k) for k in roots))
    tasks = set().union(*(dependencies(model, k) for k in requested))
    basis = contribution(model)
    auto = discover and not options.groups and basis in tasks
    needs = []
    for op in sorted(tasks):
        shape = _RECIPES[op]
        grouped = "cells" in shape
        paired = "comparison" in shape
        alternatives = auto and op in ("C02", basis)
        problem = ""
        if op in ("C05", "C06") and op != basis:
            problem = "该输出没有本方法要求的可加性或比率恒等式。"
        if op == "C07" and model.output not in model.formulas:
            problem = "没有有序公式。"
        if "actual" in shape and model.policy.compare == "relative":
            problem = "相对变化只开放总量比较。"
        if op == "C09":
            problem = "调查需要选定原件并单独授权。"
        if op == "C10" and not isinstance(model, DefinitionGraph):
            problem = "跨版求值须另行选择原件。"
        needs.append({"operation": op, "required": op in required, "materials": MATERIALS[op],
                      "origin": "request" if op in options.operations + options.preferred else "prerequisite",
                      "proofs": list(shape), "scope": scope, "issue": problem,
                      "depends": sorted(dependencies(model, op) - {op}),
                      "access": op in ({"C01", "C04"} if comparing else {"C01"}),
                      "states": list(measures(model)) if "states" in shape else [],
                      "sides": ["target", "reference"] if paired or grouped and actual_pair else ["target"],
                      "groups": options.groups if grouped else [],
                      "alternatives": sorted(dimensions(model)) if alternatives else [],
                      "rank": bool(alternatives and op == basis)})
    return needs


def _verified_values(graph: DefinitionGraph, raw: Json, support: dict[str, int], *,
                     period: Period, parent=False, composite=False) -> Json:
    """Aggregates are exact wire values. Never round them a second time in TAE."""
    states, values = {}, {}
    for key, op in graph.operands.items():
        v = raw.get(key)
        if isinstance(v, dict):
            require(v.get("operation", op.op) == op.op, "no_state", "聚合方式与口径不符。")
            v = v.get("value")
        require(type(v) in (int, str), "no_state", "缺少精确的操作数原值。")
        values[key] = number(v)
        n = support[op.fact_id]
        if op.op in ("count", "distinct"):
            require(values[key].denominator == 1 and 0 <= values[key] <= n,
                    "invalid_count", "计数须为不超过对应事实样本量的非负整数。")
            if op.op == "count" and op.where is None and op.measure_term is None:
                filtered = any(layer.effective is None
                               or (layer.effective.start < period.end and period.start < layer.effective.end)
                               for layer in graph.rule_layers if layer.target_scope == key)
                require(filtered or values[key] == n, "invalid_count", "无操作数筛选的总行数必须等于该事实的样本量。")
        require(n or not values[key], "membership_gap", "零样本事实不能有非零聚合值。")
        states[key] = {"value": exact(values[key]), "operation": op.op}
    for key, node in graph.formulas.items():
        if node.op == "metric_ref":
            require(type(raw.get(key)) in (int, str), "missing_metric", "缺少引用指标原值。")
            values[key] = number(raw[key])
            states[key] = {"value": exact(values[key]), "operation": node.op}
    certified = frozenset(k for k, op in graph.operands.items()
                          if composite and op.domain == "positive" and values[k] == 0)
    for key in certified:
        states[key]["certified_zero"] = True
    try:
        formula = {k: exact(v) for k, v in evaluate(graph, values, certified_zeros=certified).items()}
    except Refusal as exc:
        if parent or exc.code != "denominator_domain":
            raise
        return {"value": None, "states": states, "formula": {}, "undefined": exc.code}
    return {"value": formula[graph.output], "states": states, "formula": formula}


def _required_sources(graph: DefinitionGraph) -> dict[str, str | None]:
    """Collect every source without letting a later reference overwrite an explicit snapshot."""
    sources = {}
    bound = [*graph.binding.facts.values(), *graph.assurance.effective_rosters()]
    refs = [(ref.source_id, ref.snapshot_id) for ref in bound]
    refs.extend((rel.to_source_id, rel.snapshot_id) for rel in graph.binding.relations.values())
    refs.extend((control.source_id, None) for control in graph.assurance.batch_controls)
    for sid, snapshot in refs:
        previous = sources.get(sid)
        require(previous is None or snapshot is None or snapshot == previous,
                "different_scope", "同一来源声明了不同快照。")
        sources[sid] = previous if previous is not None else snapshot
    return sources


def _same_instant(raw: object, expected: datetime) -> bool:
    # A driver can spell the same instant as Z, +00:00 or a local offset.
    try:
        actual = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
    except ValueError:
        return False
    return (isinstance(actual, datetime) and actual.utcoffset() is not None and expected.utcoffset() is not None
            and actual.astimezone(UTC) == expected.astimezone(UTC))


def _verify_coordinates(graph: DefinitionGraph, material: Json, *, request: ExecutionRequestV2 | None,
                        side: str, release: ReleaseWrapperV2 | None, inputs: DefinitionGraph | None) -> None:
    """Check the dispatch coordinates, including explicit null scope and as-of, before any claim."""
    if request is None:
        # Direct accounting and C10 have sealed observations but no separate query object.
        # Validate the recorded coordinates without deriving absent fields from defaults.
        try:
            request = ExecutionRequestV2(
                **{k: material[k] for k in ("release_id", "purpose", "scope_filters", "as_of", "groups", "period")},
                reference_period=material["period"] if side == "reference" else None)
        except (KeyError, ValueError):
            raise Refusal("different_scope", "执行回执缺少有效的请求坐标。") from None
    expected = execution_coordinates(graph, request, side)
    if request.as_of is not None:
        require(_same_instant(material.get("as_of"), request.as_of),
                "different_scope", "执行知识时点与获准请求不符。")
        material = {**material, "as_of": expected["as_of"]}
    require(expected.keys() <= material.keys() and digest({k: material[k] for k in expected}) == digest(expected),
            "different_scope", "执行回执与请求坐标或口径不一致。")
    if release is not None:
        require(release.definition == graph and release.space_id == graph.space_id
                and release.release_id == request.release_id, "release_mismatch", "执行发布身份不一致。")
    fingerprint = release.fingerprint if release else expected["graph_fingerprint"]
    require(material.get("release_fingerprint") == fingerprint, "release_mismatch", "执行发布指纹不一致。")
    require(not graph.provenance.get("replay_only") and request.purpose in graph.binding.uses
            and (graph.lifecycle == "published" or request.purpose == "explore"),
            "not_approved", "本口径未获准用于该用途。")
    actor, pins = material.get("actor_domain"), material.get("source_pins")
    require(isinstance(actor, str) and actor.strip(), "different_scope", "缺少执行授权域。")
    # The executed rule always requires its own dimensions. A crossed input
    # may add sources, but cannot displace a source or change a declared pin.
    rule = _required_sources(graph)
    extra = _required_sources(inputs) if inputs is not None and inputs is not graph else {}
    require(isinstance(pins, dict) and rule.keys() <= pins.keys() <= rule.keys() | extra.keys()
            and all(isinstance(pin, str) and pin.strip() for pin in pins.values())
            and all(snapshot is None or pins.get(sid) == snapshot
                    for axis in (rule, extra) for sid, snapshot in axis.items()),
            "different_scope", "执行来源或快照与口径绑定不一致。")


def _verify_fact_proof(graph: DefinitionGraph, result: ExecutionResultV2, fid: str, period: Period) -> FactAssuranceProof:
    receipt, material = result.assurance, result.replay_material
    pins = material["source_pins"]
    proof = receipt.fact_proofs[fid]
    require(isinstance(proof, FactAssuranceProof) and proof.fact_id == fid
            and proof.source_pin == pins.get(graph.binding.facts[fid].source_id),
            "different_scope", "事实证明的身份或来源快照不一致。")
    try:
        proof = FactAssuranceProof.model_validate(proof.wire())
    except ValueError:
        raise Refusal("incomplete", "事实证明缺少有效的控制或执行依据。") from None
    for join in proof.join_proofs:
        rel = graph.binding.relations.get(join.edge_id)
        require(join.fact_id == fid and rel is not None and rel.from_fact == fid
                and join.role == rel.role and join.to_table == rel.to_table
                and join.temporal_mode == rel.temporal_mode and join.temporal_anchor == rel.temporal_anchor
                and join.to_source_id == rel.to_source_id and join.to_source_pin == pins.get(rel.to_source_id)
                and (rel.snapshot_id is None or join.to_source_pin == rel.snapshot_id)
                and (join.to_snapshot_id is None or join.to_snapshot_id == join.to_source_pin)
                and (join.as_of_applied is None or _same_instant(material["as_of"], join.as_of_applied)),
                "different_scope", "关联证明的事实、来源或快照与执行坐标不一致。")
    require(proof.achieved_level >= max(receipt.requested_level, receipt.achieved_level),
            "insufficient_assurance", "事实级完整性不足或缺少控制证明。")
    empty = set(proof.verified_empty_days)
    require(not (proof.missing_days or proof.missing_keys_count or proof.extra_keys_count
                 or proof.duplicate_keys_count) and (not empty or (
                     graph.assurance.allow_empty_days and receipt.allow_empty_days
                     and all(period.start <= d < period.end for d in empty))),
            "incomplete", "事实证明含未获准的空日、缺日、缺键、多键或重键。")
    require((proof.raw_row_count == 0) == (len(empty) == period.days),
            "membership_gap", "事实原始行数与整期空日证明不符。")
    return proof


def _verify_support(graph: DefinitionGraph, result: ExecutionResultV2, parents: dict[str, int], period: Period) -> None:
    receipt, material = result.assurance, result.replay_material
    proofs = receipt.fact_proofs
    empty = set(receipt.verified_empty_days)
    # Empty proof maps disappear on serialization. Only a legacy single-fact
    # receipt can establish support without its own fact proof.
    phase_two = {"fact_proofs", "rule_schedules", "rule_schedule_digests", "join_proofs",
                 "statement_digests", "proof_digest"}
    needs_proofs = (len(graph.facts) > 1 or "fact_proofs" in receipt.model_fields_set
                    or not phase_two.isdisjoint(material) or material.get("fact_proofs_required")
                    or material.get("phase2") or material.get("edition") == "tse.graph/2.2.0")
    require(isinstance(proofs, dict) and (proofs.keys() == graph.facts.keys() or not proofs and not needs_proofs),
            "membership_gap", "每个事实必须有且仅有一份独立完整性证明。")
    raw_counts = material.get("raw_counts", {})
    require(isinstance(raw_counts, dict) and raw_counts.keys() <= parents.keys(),
            "membership_gap", "原始行数与事实范围不符。")
    covered = set()
    for fid, count in parents.items():
        require(type(count) is int and count >= 0, "membership_gap", "事实父级样本量无效。")
        verified_empty = len(parents) == 1 and len(empty) == period.days
        if proofs:
            proof = _verify_fact_proof(graph, result, fid, period)
            covered.update(proof.verified_empty_days)
            require(count <= proof.raw_row_count and raw_counts.get(fid, proof.raw_row_count) == proof.raw_row_count,
                    "membership_gap", "事实父级支持度或原始行数与独立证明不符。")
            verified_empty = proof.raw_row_count == 0
        if fid in raw_counts:
            raw = raw_counts[fid]
            require(type(raw) is int and count <= raw and (raw == 0) == verified_empty,
                    "membership_gap", "事实支持度或空日证明与原始行数不符。")
        require(verified_empty if count == 0 else not verified_empty and count >= graph.policy.min_group_size,
                "small_population", "父级支持度未达到批准的最小样本量或缺少该事实的空日证明。")
    require(not proofs or empty <= covered, "membership_gap", "回执空日缺少对应事实的证明。")
    if "fact_proofs" in material:
        require(material["fact_proofs"] == {fid: proof.wire() for fid, proof in proofs.items()},
                "membership_gap", "执行材料与回执的事实证明不一致。")
    if "join_proofs" in material:
        require(material["join_proofs"] == {fid: [join.wire() for join in proof.join_proofs]
                                            for fid, proof in proofs.items()},
                "membership_gap", "执行材料与回执的关联证明不一致。")


def _verify_receipt(graph: DefinitionGraph, result: ExecutionResultV2, request: ExecutionRequestV2 | None) -> Period:
    receipt = result.assurance
    level = receipt.achieved_level
    require(receipt.numeric_mode == graph.numeric.mode, "numeric_policy", "回执数值精度与口径不同。")
    require(level in ("L1", "L2", "L3") and receipt.requested_level in ("L1", "L2", "L3")
            and level >= receipt.requested_level and (request is None or level >= request.requested_assurance)
            and (graph.lifecycle != "published" or level >= graph.assurance.minimum_publish_level),
            "insufficient_assurance", "执行回执未达到要求的完整性门槛。")
    require(receipt.trust_label.startswith(level) and (level == "L1" or
            receipt.control_digest and receipt.control_digest.strip()),
            "insufficient_assurance", "执行回执缺少相应的完整性证明。")
    period = Period.model_validate(result.replay_material["period"])
    require(all(type(d) is date and period.start <= d < period.end for d in receipt.verified_empty_days)
            and not (receipt.missing_days or receipt.missing_keys_count or receipt.extra_keys_count
                 or receipt.duplicate_keys_count) and (not receipt.verified_empty_days or
                 graph.assurance.allow_empty_days and receipt.allow_empty_days),
            "incomplete", "实收回执存在未获准的空日、缺日、缺键、多键或重键。")
    require(result.parent_total is not None, "no_value", "缺少独立父级原值。")
    return period


def execution_parent(graph: DefinitionGraph, result: ExecutionResultV2, *, side: str | None = None,
                     request: ExecutionRequestV2 | None = None, release: ReleaseWrapperV2 | None = None,
                     inputs: DefinitionGraph | None = None, _composite=False) -> Json:
    # Referenced totals may only enter via composite_endpoint's verified children.
    require(not references(graph) and (inputs is None or not references(inputs)),
            "unresolved_metric", "引用指标须提供完整的固定发布与子执行证明。")
    checked_unit(graph)
    if side is None:
        side = result.replay_material.get("side")
        require(side in ("reference", "target", "trial"), "different_scope", "执行回执缺少端点坐标。")
    _verify_coordinates(graph, result.replay_material, request=request, side=side, release=release, inputs=inputs)
    period = _verify_receipt(graph, result, request)
    parent = {"value": exact(number(result.parent_total))}
    if graph.scalar_only:
        require(not result.full_partitions and not result.parent_operands, "scalar_only", "固定标量没有分区或操作数。")
        return parent
    parents = result.replay_material.get("parent_support")
    require(isinstance(parents, dict) and parents.keys() == graph.facts.keys(),
            "membership_gap", "缺少各事实的独立父级计数。")
    _verify_support(graph, result, parents, period)
    parent = _verified_values(graph, result.parent_operands, parents, period=period, parent=True, composite=_composite)
    require(number(parent["value"]) == number(result.parent_total), "endpoint_mismatch",
            "独立父级操作数不能还原原值。")
    return parent


def execution_domain(result: ExecutionResultV2) -> str:
    keys = ("actor_domain", "release_id", "release_fingerprint", "graph_fingerprint", "purpose",
            "scope_filters", "source_pins", "as_of", "groups")
    material = result.replay_material
    require(all(k in material for k in keys), "different_scope", "执行回执缺少授权、发布或筛选坐标。")
    return digest({k: material[k] for k in keys})


def same_execution_domain(base: ExecutionResultV2, target: ExecutionResultV2) -> None:
    require(execution_domain(base) == execution_domain(target),
            "different_scope", "两端执行的授权、发布或筛选范围不同。")


def execution_endpoint(graph: DefinitionGraph, result: ExecutionResultV2 | CompositeExecutionResultV3,
                       groups: list[str], *, side: str | None = None,
                       request: ExecutionRequestV2 | None = None, release: ReleaseWrapperV2 | None = None,
                       _composite=False) -> Json:
    """Adapt *only* independent parent aggregates and the full partition.

    The frozen wire supports flat logical columns or separate members/operands.
    Keep the actual assurance receipt and full-partition digest. Group totals
    alone are never represented as a key-level L3 membership proof.
    """
    if isinstance(result, CompositeExecutionResultV3):
        return composite_endpoint(graph, result, groups, side=side, request=request, release=release)
    parent = execution_parent(graph, result, side=side, request=request, release=release, _composite=_composite)
    require(len(groups) == len(set(groups)) and set(groups) <= dimensions(graph),
            "different_grain", "执行维度须为不重复的已核准角色。")
    require(len(result.full_partitions) <= graph.policy.max_groups, "too_many_groups", "实收分区超过批准上限。")
    replay = result.replay_material
    period = Period.model_validate(replay["period"])
    require(replay["groups"] == groups and (groups or not result.full_partitions),
            "different_grain", "实收分区与请求维度不同。")
    partition_digest = digest(result.full_partitions)
    require((not groups and "partition_digest" not in replay) or replay.get("partition_digest") == partition_digest,
            "membership_gap", "分区摘要与原始完整分区不同。")
    parents = replay.get("parent_support")
    counts = dict.fromkeys(graph.facts, 0)
    cells = []
    seen = set()
    for row in result.full_partitions:
        raw = row.get("members", row)
        members = [raw.get(g) for g in groups] if isinstance(raw, dict) else raw
        require(isinstance(members, list) and len(members) == len(groups)
                and all(type(v) in (str, int, bool) for v in members), "missing_role", "分区缺少业务成员。")
        key = tuple(str(v) if type(v) is not bool else str(v).lower() for v in members)
        require(key not in seen, "duplicate_cell", "分区成员不唯一。")
        seen.add(key)
        if "groups" in row and isinstance(row["groups"], dict):
            require(row["groups"] == dict(zip(groups, members, strict=True)),
                    "membership_gap", "分区成员与维度坐标不一致。")
        values = row.get("operands", row.get("states", row))
        require(isinstance(values, dict), "no_state", "执行分区缺少操作数。")
        support = row.get("support")
        if type(support) is int and len(counts) == 1:
            support = {next(iter(counts)): support}
        require(isinstance(support, dict) and support.keys() == counts.keys() and all(
            type(n) is int and (n >= graph.policy.min_group_size or
                                n == 0 and graph.facts[fid].missing_group == "structural_zero")
            for fid, n in support.items()), "small_group", "事实分区样本量不足或缺少样本量证明。")
        for fid, n in support.items():
            counts[fid] += n
        cell = _verified_values(graph, values, support, period=period, composite=_composite)
        if "value" in row and ("value" not in graph.operands or values is not row):
            supplied = row["value"]
            require((supplied is None and cell["value"] is None) or
                    (type(supplied) in (int, str) and cell["value"] is not None
                     and number(supplied) == number(cell["value"])), "endpoint_mismatch", "分区原值与操作数不符。")
        labels = [graph.glossary.value_label(g, v) for g, v in zip(groups, key, strict=True)]
        cells.append({**cell, "members": list(key), "labels": labels, "support": min(support.values())})
    require(not groups or parents == counts,
            "membership_gap", "全量分区计数与独立父级计数不符。")
    receipt = result.assurance
    proof = {"plan_id": result.plan_id, "assurance": receipt.wire(), "full_partition": partition_digest,
             "parent_support": parents, "graph_fingerprint": replay["graph_fingerprint"],
             "domain": execution_domain(result), "side": replay["side"]}
    # Keep the normalized evidence linked to the verified wire digest and coordinates.
    proof["verified_cells"] = digest([proof, parent, groups, cells])
    return {"id": result.plan_id, "kind": "actual", "parent": parent, "groups": groups, "cells": cells,
            "partition": proof, "coverage": {"execution": {"complete": receipt.achieved_level != "L1"}},
            "assurance": receipt.wire(), "parent_origin": "independent_reduction"}


def _composite_cells(graph, groups, result, local, children):
    """Join only certified complete partitions by full member identity, never by row order."""
    if not groups:
        return []
    sources = list(children.values()) + ([local] if local else [])
    indices = [{tuple(row["members"]): row for row in point["cells"]} for point in sources]
    require(indices and indices[0] and all(idx.keys() == indices[0].keys() for idx in indices),
            "unaligned_members", "引用指标未提供完全对齐的成员分区，不能补零。")
    require(len(result.full_partitions) == len(indices[0]) and result.replay_material.get("partition_complete", True),
            "unaligned_members", "已核验的联合分区未覆盖所有子指标成员。")
    require(len(indices[0]) <= graph.policy.max_groups, "too_many_groups", "复合指标分区超过批准上限。")
    cells = []
    for key in sorted(indices[0]):
        parts = [idx[key] for idx in indices]
        raw = {name: row["value"] for name, row in zip(children, parts[:len(children)], strict=True)}
        require(None not in raw.values(), "undefined_intermediate", "引用指标的成员原值未定义。")
        support = min(row["support"] for row in parts)
        require(all(not p["support"] or p["support"] >= graph.policy.min_group_size for p in parts),
                "small_group", "复合指标的成员支持度不足。")
        values = {**raw, **(parts[-1]["states"] if local else {})}
        # Local fact counts and count domains were already verified on their
        # own fact-backed subgraph. Do not infer them from cross-source support.
        inputs = {k: number(v["value"] if isinstance(v, dict) else v) for k, v in values.items()}
        states = {**(parts[-1]["states"] if local else {}),
                  **{k: {"operation": "metric_ref", "value": v} for k, v in raw.items()}}
        try:
            zeros = frozenset(k for k, s in states.items() if s.get("certified_zero"))
            formula = {k: exact(v) for k, v in evaluate(graph, inputs, certified_zeros=zeros).items()}
            cell = {"value": formula[graph.output], "formula": formula}
        except Refusal as exc:
            if exc.code != "denominator_domain":
                raise
            cell = {"value": None, "formula": {}, "undefined": exc.code}
        cells.append({**cell, "states": states, "members": list(key), "labels": parts[0]["labels"],
                      "support": support})
    return cells


def composite_endpoint(graph: DefinitionGraph, result: CompositeExecutionResultV3, groups: list[str], *,
                       side: str | None = None, request: ExecutionRequestV2 | None = None,
                       release: ReleaseWrapperV2 | None = None) -> Json:
    """Normalize a verified DAG bottom-up. Synthetic parents carry no child operands on the wire."""
    try:
        result = CompositeExecutionResultV3.model_validate(result.wire())
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise Refusal("invalid_composite", "复合指标的依赖、来源、闭合水位或执行证明不一致。") from None
    dag = verified_bundle(graph, result.dag)
    parent = dag.parent_release
    require(parent.definition == graph and (release is None or release == parent),
            "release_mismatch", "执行发布与复合指标身份不一致。")
    material = result.parent_result.replay_material
    side = side or material.get("side")
    if request is None:
        request = ExecutionRequestV2(
            release_id=parent.release_id, period=result.watermark_closure.period,
            reference_period=result.watermark_closure.period if side == "reference" else None,
            purpose=material["purpose"], scope_filters=material.get("scope_filters"),
            groups=groups, as_of=result.watermark_closure.as_of,
            requested_assurance=result.parent_result.assurance.requested_level,
        )
    require(groups == request.groups and len(set(groups)) == len(groups),
            "different_grain", "复合指标的执行维度与请求不一致。")
    expected = execution_coordinates(graph, request, side)
    require(all(k in material and (digest(material[k]) == digest(v) or
                                  k == "as_of" and v is not None and _same_instant(material[k], request.as_of))
                for k, v in expected.items()), "different_scope", "复合指标执行回执与请求坐标不一致。")

    points, primitives, certified = {}, {}, []
    for rid in [*dag.topological_releases, parent.release_id]:
        is_parent = rid == parent.release_id
        rel = parent if is_parent else dag.resolved_releases[rid]
        res = result.parent_result if is_parent else result.child_results[rid]
        g, refs = rel.definition, references(rel.definition)
        require(not g.provenance.get("replay_only"), "not_approved", "引用指标仅获准历史回放。")
        _verify_receipt(g, res, request)
        empty = set(res.assurance.verified_empty_days)
        require(len(empty) == len(res.assurance.verified_empty_days), "incomplete", "完整性回执包含重复的空日。")
        if g.scalar_only:
            require(rid not in primitives, "player_mismatch", "跨指标基础量身份不唯一。")
            points[rid] = {"parent": {"value": res.parent_total}, "partition": {}, "cells": []}
            primitives[rid] = res.parent_total
            continue
        local = None
        if g.facts:
            local = execution_endpoint(
                local_fact_subgraph(g) if refs else g, result.hybrid_local_results[rid] if refs else res,
                groups, side=side, request=request.model_copy(update={"release_id": rid}),
                release=None if refs else rel, _composite=True,
            )
            for key, raw in res.parent_operands.items():
                name = key if is_parent else f"{rid}:{key}"
                require(name not in primitives, "player_mismatch", "跨指标基础量身份不唯一。")
                primitives[name] = raw
                if local["parent"]["states"][key].get("certified_zero"):
                    certified.append(name)
        if not refs:
            points[rid] = local
            continue
        inputs = [result.child_results[child] for child in set(refs.values())]
        if local:
            inputs.append(result.hybrid_local_results[rid])
        common_empty = set.intersection(*(set(item.assurance.verified_empty_days) for item in inputs))
        require(empty == common_empty, "incomplete", "复合指标的空日与组成项的共同证明不符。")
        if "partition_digest" in res.replay_material:
            require(res.replay_material["partition_digest"] == digest(res.full_partitions),
                    "membership_gap", "复合指标完整分区与原始摘要不一致。")
        children = {key: points[child] for key, child in sorted(refs.items())}
        counts = local["partition"]["parent_support"] if local else {}
        raw = {**res.parent_operands, **{k: p["parent"]["value"] for k, p in children.items()}}
        values = _verified_values(g, raw, counts, period=result.watermark_closure.period, parent=True, composite=True)
        require(number(values["value"]) == number(res.parent_total),
                "endpoint_mismatch", "引用指标不能还原独立父值。")
        issue = {}
        try:
            cells = _composite_cells(g, groups, res, local, children)
        except Refusal as exc:
            # A failure to establish a common partition cannot invalidate
            # the independently verified parent or manufacture a cell.
            issue = {"partition_issue": exc.wire()}
            cells = []
        receipt = res.assurance.wire()
        proof = {"plan_id": res.plan_id, "assurance": receipt, "parent_support": counts,
                 "full_partition": digest(res.full_partitions), "dependency_digest": dag.dependency_digest,
                 "linked_groups_digest": digest([group.wire() for group in dag.linked_player_groups]),
                 "children": {k: digest(p["partition"]) for k, p in children.items()},
                 "local": digest(local["partition"]) if local else None,
                 "graph_fingerprint": digest(g.wire()), "domain": execution_domain(res), "side": side}
        proof["verified_cells"] = digest([proof, values, groups, cells])
        points[rid] = {"id": res.plan_id, "kind": "actual", "parent": values, "groups": groups,
                       "cells": cells, "partition": proof, "assurance": receipt,
                       "coverage": {"execution": {"complete": res.assurance.achieved_level != "L1"}},
                       "parent_origin": "independent_reduction", **issue}
    return {**points[parent.release_id], "primitive_values": primitives, "certified_zeros": sorted(certified)}
