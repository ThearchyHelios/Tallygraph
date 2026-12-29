"""C10. Every coordinate is supplied by a governed evaluation, never user input."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from fractions import Fraction

from ..contracts import Json, Period, Refusal, digest, exact, number, require
from ..tsm.capabilities import restriction
from ..tsm.evaluation import Model, delta_scale, delta_unit, dimensions
from ..tsm.identity import executable_identity, version_domain
from ..tsm.metrics import references
from ..v2_contracts import (
    BiTemporalAttributionResult, BiTemporalEvidence, DefinitionGraph, ExecutionRequestV2,
    ExecutionResultV2, ReleaseWrapperV2,
)
from ..v2_contracts.tsm_ir import _validate_literal_domain
from .requirements import _required_sources, execution_parent

_AXES = {"restate": ("10", "11"), "ordered": ("00", "01", "11"),
         "symmetric": ("00", "01", "10", "11")}


def _require_local_rules(releases: tuple[ReleaseWrapperV2, ReleaseWrapperV2]) -> None:
    # Both C10 evidence formats carry only ExecutionResultV2. Even an unused
    # rule axis cannot establish a referenced release's pins and child results.
    require(not any(references(r.definition) for r in releases),
            "unresolved_metric", "跨版重述缺少引用指标的固定发布与子执行证明。")


def _observation(result: ExecutionResultV2) -> str:
    """Compare exact amounts, including primitives that might cancel in the output."""
    operands = {key: exact(number(raw)) for key, raw in result.parent_operands.items()}
    return digest([exact(number(result.parent_total)), operands, result.replay_material.get("parent_support")])


@dataclass(frozen=True)
class VersionEvidence:
    """Supplied by the authorized restatement action, never by AnalysisOptions."""
    previous: ReleaseWrapperV2
    cells: dict[str, ExecutionResultV2]
    mode: str = "restate"

    def bind_reference(self, current: ReleaseWrapperV2, request: ExecutionRequestV2,
                       reference: ExecutionResultV2 | None) -> None:
        """Bind input 0 to the requested window and the independently supplied C04 observation."""
        if request.reference_period is None:
            return  # Standalone version allocations can carry their own approved input pair.
        window = request.reference_period.wire()
        for key in ("00", "10"):
            cell = self.cells.get(key)
            if cell is None:
                continue
            material = cell.replay_material
            require(material.get("period") == window and "as_of" in material
                    and material["as_of"] == request.wire()["as_of"],
                    "different_scope", "跨版参照输入与请求的参照业务窗或时点不同。")
            if reference is None:
                continue
            require(material.get("source_pins") == reference.replay_material.get("source_pins"),
                    "different_scope", "跨版参照输入与原参照的快照不同。")
            # Even ordered allocation (00, 01, 11) has a second observation
            # of the current rule when the two releases differ only in wording.
            if key == "10" or executable_identity(self.previous.definition) == executable_identity(current.definition):
                require(_observation(cell) == _observation(reference), "inconsistent_observation",
                        "跨版参照原值或基础量与同一输入的比较原件不同。")


def allocate(model: Model, cells: Json, mode: str) -> Json:
    if isinstance(model, DefinitionGraph):
        require(not references(model), "unresolved_metric", "跨版重述缺少引用指标的固定发布与子执行证明。")
        require(not model.scalar_only and not restriction(model, "C10"),
                "not_approved", "跨版求值缺少可复核的操作数或授权。")
    require(mode in _AXES, "version_method", "未登记的跨版分配方法。")
    require(set(_AXES[mode]) <= cells.keys(), "version_material", "缺少跨版求值坐标。")
    require(model.policy.compare != "relative", "version_quantity", "跨版分配需要绝对量或百分点。")
    scale = delta_scale(model)
    v = {k: number(row["value"]) * scale for k, row in cells.items()}
    result = {"mode": mode, "unit": delta_unit(model), "cells": cells}
    if mode == "restate":
        change = v["11"] - v["10"]
        return {**result, "method": "version.restate/1", "restated": exact(change)}
    delta = v["11"] - v["00"]
    if mode == "ordered":
        inputs, rules = v["01"] - v["00"], v["11"] - v["01"]
        method = "version.ordered/1"
    else:
        require(mode == "symmetric", "version_method", "未登记的跨版分配方法。")
        inputs = ((v["01"] - v["00"]) + (v["11"] - v["10"])) / 2
        rules = ((v["10"] - v["00"]) + (v["11"] - v["01"])) / 2
        method = "version.symmetric/1"
    require(inputs + rules == delta, "version_residual", "跨版分配未能还原原报差额。")
    return {**result, "method": method, "delta": exact(delta), "inputs": exact(inputs), "rules": exact(rules)}


def allocate_v2(before: ReleaseWrapperV2, after: ReleaseWrapperV2,
                cells: dict[str, ExecutionResultV2], mode: str) -> Json:
    """Verify each rule against an independent release, then each pinned input and observation."""
    require(mode in _AXES and set(cells) == set(_AXES[mode]), "version_material", "跨版求值坐标不完整。")
    versions = (before, after)
    require(all(isinstance(v, ReleaseWrapperV2) for v in versions) and before.release_id != after.release_id
            and before.fingerprint != after.fingerprint, "version_material", "请提供两个独立的发布身份和指纹。")
    _require_local_rules(versions)
    require(all(not g.scalar_only and "restate" in g.binding.uses and not restriction(g, "C10")
                for g in (before.definition, after.definition)), "not_approved", "两套口径均须具备跨版求值授权。")
    require(version_domain(before.definition) == version_domain(after.definition),
            "no_common_domain", "两端指标、粒度、单位、日历或精度不可比。")
    rules = [executable_identity(v.definition) for v in versions]
    daily_rate = after.definition.policy.unequal_months == "daily_rate"
    inputs, observations, coordinates = {}, {}, {}
    domain = None
    for key in _AXES[mode]:
        result = cells[key]
        material = result.replay_material
        rule, side = key
        release = versions[int(rule)]
        parent = execution_parent(release.definition, result, side=("reference", "target")[int(side)],
                                  release=release, inputs=versions[int(side)].definition)
        require(material["purpose"] == "restate", "not_approved", "原件未经重述授权。")
        scope = digest([material["actor_domain"], material["scope_filters"]])
        domain = domain or scope
        source = digest([scope, material["period"], material["source_pins"], material["as_of"]])
        require(domain == scope and inputs.setdefault(side, source) == source,
                "no_common_domain", "跨版求值的输入坐标不一致。")
        # Side names and plan IDs are not inputs. Re-evaluating a fixed rule on
        # one input must reproduce every primitive, even if discrepancies cancel.
        observation = _observation(result)
        require(observations.setdefault((rules[int(rule)], source), observation) == observation,
                "inconsistent_observation", "相同规则和输入的原值或基础量不同。")
        value = parent["value"]
        if daily_rate:
            days = Period.model_validate(material["period"]).days
            value = exact(number(value) / days)
        coordinates[key] = {"value": value, "formula": parent["formula"],
                            "release_id": release.release_id, "rules": release.fingerprint,
                            "input": source, "plan_id": result.plan_id, "assurance": result.assurance.wire()}
    result = allocate(after.definition, coordinates, mode)
    if daily_rate:
        result["unit"] += "/天"
    return result


_BITEMPORAL = {"ordered_data_first": ("00", "01", "11"), "ordered_rule_first": ("00", "10", "11"),
               "symmetric": ("00", "01", "10", "11")}


def _cell_request(evidence: BiTemporalEvidence, release: ReleaseWrapperV2, instant: datetime,
                  material: Json) -> ExecutionRequestV2:
    """A single-period replay may use a fresh target or the saved reference side."""
    graph = release.definition
    require(material.get("side") in ("target", "reference") and material.get("purpose") == "restate",
            "not_approved", "重述仅接受获准的正式执行端点。")
    try:
        request = ExecutionRequestV2(release_id=release.release_id, purpose="restate", period=evidence.period,
                                     reference_period=evidence.period if material["side"] == "reference" else None,
                                     groups=material["groups"], scope_filters=material["scope_filters"], as_of=instant)
        require(len(set(request.groups)) == len(request.groups) and set(request.groups) <= dimensions(graph),
                "different_scope", "重述维度与口径不符。")
        selected = set(request.groups)
        if request.scope_filters:
            for leaf in request.scope_filters.leaves():
                _validate_literal_domain(leaf, graph.glossary.terms[leaf.term_id])
                selected.add(leaf.term_id)
        for fid in graph.facts:
            available = set(graph.binding.facts[fid].term_columns)
            for rel in graph.binding.relations.values():
                if rel.from_fact == fid:
                    available.update(rel.exposed_terms)
            require(selected <= available, "different_scope", "重述维度或限定条件未绑定至该事实。")
    except (ValueError, KeyError, TypeError):
        raise Refusal("different_scope", "重述缺少有效的维度或限定条件。") from None
    return request


def restate_bitemporal(evidence: BiTemporalEvidence) -> BiTemporalAttributionResult:
    """Recheck each sealed observation, even for a duplicate or an unused fourth cell.

    The first index selects the rule. The second selects an input snapshot and
    UTC knowledge instant. Neither an endpoint label nor a plan ID defines an axis.
    """
    releases = evidence.original_release, evidence.current_release
    _require_local_rules(releases)
    before, after = (r.definition for r in releases)
    instants = evidence.as_of_before, evidence.as_of_after
    mode = evidence.mode
    require(mode in _BITEMPORAL and all(t.utcoffset() is not None for t in instants)
            and instants[0].astimezone(UTC) <= instants[1].astimezone(UTC),
            "version_material", "双时间重述需要已登记的方法及有序且带时区的知识时点。")
    require(all(g.policy.compare != "relative" for g in (before, after)),
            "version_quantity", "双时间重述仅支持绝对量或百分点。")
    require(all(not g.scalar_only and "restate" in g.binding.uses and not restriction(g, "C10")
                for g in (before, after)), "not_approved", "两套口径均须具备跨版求值授权。")
    require((releases[0].release_id != releases[1].release_id or releases[0] == releases[1])
            and (releases[0].fingerprint != releases[1].fingerprint or before == after),
            "release_mismatch", "同一发布身份或指纹不能指向不同口径。")
    gaps = []
    comparable = version_domain(before) == version_domain(after) and delta_unit(before) == delta_unit(after)
    if not comparable:
        gaps.append("no_common_domain（指标、粒度、单位、日历或精度不可比）")
    for i, graph in enumerate((before, after)):
        if any(not graph.binding.facts[fid].known_at_column for fid in graph.facts):
            gaps.append(f"unsupported_as_of（口径 {i} 缺少事实知识时点列）")

    # Identical arithmetic in two incompatible business domains does not
    # authorize a cross-domain equality claim. Duplicate cells within each
    # sealed graph must still agree even if attribution is unavailable.
    rules = [executable_identity(g) if comparable else digest(g.wire()) for g in (before, after)]
    sources = [_required_sources(g) for g in (before, after)]
    values, coordinates, observations, pins_at = {}, {}, {}, {}
    shared = None
    for key in ("00", "01", "10", "11"):
        cell = getattr(evidence, "cell_" + key, None)
        if cell is None:
            if key in _BITEMPORAL[mode]:
                gaps.append(f"missing_history（缺少 cell_{key}）")
            continue
        rule, side = map(int, key)
        release, instant = releases[rule], instants[side]
        material = cell.replay_material
        request = _cell_request(evidence, release, instant, material)
        utc = instant.astimezone(UTC).isoformat()
        pins = material.get("source_pins")
        require(isinstance(pins, dict) and sources[rule].keys() <= pins.keys()
                and all(sources[side].get(sid) in (None, pin) for sid, pin in pins.items()),
                "different_scope", "重述端点未固定执行规则所需的全部来源或输入快照不一致。")
        # Serialized evidence can carry the common vector for both rules.
        # A per-rule vector must independently cover its own sources. Never
        # borrow a missing pin from another cell at the same instant.
        seen = pins_at.setdefault(utc, {})
        for sid, pin in pins.items():
            require(seen.setdefault(sid, pin) == pin,
                    "different_scope", "同一知识时点的来源快照不一致。")
        peer = releases[1 - rule].definition if pins.keys() - sources[rule].keys() else None
        # Validate all coordinates before interpreting absence of history. An
        # invalid seal in another cell must still refuse the entire request.
        try:
            parent = execution_parent(release.definition, cell, release=release, request=request, inputs=peer)
        except Refusal as exc:
            if exc.code in ("no_value", "unsupported_as_of") or (
                    exc.code == "insufficient_assurance" and cell.assurance.achieved_level == "L1"):
                gaps.append(f"cell_{key} {exc.code}（{cell.assurance.achieved_level}）")
                parent = None
            else:
                raise
        scope = digest([material["actor_domain"], material["groups"], material["scope_filters"]])
        if shared is None:
            shared = scope
            selected = set(request.groups)
            if request.scope_filters:
                selected.update(request.scope_filters.referenced_terms())
            for term_id in sorted(selected):
                terms = [g.glossary.terms.get(term_id) for g in (before, after)]
                if not all(terms) or len({(t.kind, t.value_kind, t.unit) for t in terms}) != 1:
                    gaps.append("no_common_domain（维度或限定词条含义已变更）")
                    break
        require(scope == shared, "different_scope", "重述各端点的授权、维度或筛选不一致。")
        if parent is None:
            continue
        observed = _observation(cell)
        require(observations.setdefault((rules[rule], utc), observed) == observed,
                "inconsistent_observation", "相同执行口径和知识时点下的基础量或支持度不同。")
        values[key] = number(parent["value"])
        coordinates[key] = {"plan_id": cell.plan_id, "release_id": release.release_id,
                            "release_fingerprint": release.fingerprint, "graph_fingerprint": material["graph_fingerprint"],
                            "observation": observed, "assurance": cell.assurance.achieved_level}
    # Both rules identify the same input axis even when they read different
    # dimensions. Seal the union only after checking every individual vector.
    for key, coordinate in coordinates.items():
        utc = instants[int(key[1])].astimezone(UTC).isoformat()
        coordinate["input"] = digest([shared, evidence.period.wire(), utc, digest(pins_at[utc])])
    common = dict(method=f"bitemporal.{mode}/1", period=evidence.period, as_of_before=instants[0],
                  as_of_after=instants[1], coordinates=coordinates)
    if gaps:
        return BiTemporalAttributionResult(**common, status="insufficient_evidence", uncertain_items=gaps)

    daily = after.policy.unequal_months == "daily_rate"
    unit = delta_unit(after) + ("/天" if daily else "")
    require(len(unit) <= 40, "invalid_unit", "重述计量单位（含日均后缀）超过 40 个字符。")
    scale = Fraction(delta_scale(after), evidence.period.days if daily else 1)
    v = {key: value * scale for key, value in values.items()}
    delta = v["11"] - v["00"]
    if mode == "ordered_data_first":
        data = v["01"] - v["00"]
    elif mode == "ordered_rule_first":
        data = v["11"] - v["10"]
    else:
        data = ((v["01"] - v["00"]) + (v["11"] - v["10"])) / 2
    return BiTemporalAttributionResult(
        **common, unit=unit,
        original_reported=exact(v["00"]), current_restated=exact(v["11"]), total_delta=exact(delta),
        data_revision_delta=exact(data), qualification_and_rule_delta=exact(delta - data))


class DefaultBiTemporalRestater:
    restate_bitemporal = staticmethod(restate_bitemporal)
