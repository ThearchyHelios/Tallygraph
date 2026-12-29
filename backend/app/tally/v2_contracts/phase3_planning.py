"""Contract 6 (Phase 3): Cross-Metric DAG, Goal-Driven TAE Planning & Bounded Multi-Dim Discovery.

Strictly acyclic Tier-3 contract module (imports only `contracts`, `tsm_ir`, `tse_plan`).
Preserves all Phase 1 (`tae.graph/2.0.0`) and Phase 2 (`tae.graph/2.2.0`) wire shapes & replay bytes.
"""
from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction
from typing import Literal, Protocol, Self, runtime_checkable

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Operation, Period, Refusal, digest, exact, number
from .tse_plan import ExecutionResultV2
from .tsm_ir import _ASSURANCE_RANK, AssuranceLevel, DefinitionGraph, ReleaseWrapperV2

EDITION_V3 = "tae.graph/3.0.0"
AnalysisGoalKind = Literal["read", "compare", "locate_drivers", "formula_decompose", "multi_dim_discover", "restate"]
_MAX_METRIC_DAG_DEPTH = 16
_MAX_METRIC_RELEASES = 32


def _check_tz_aware(value: datetime | None, field_name: str) -> None:
    if value is not None and value.utcoffset() is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")


def _metric_dag_digest(resolved_releases: dict[str, ReleaseWrapperV2], topological_releases: list[str]) -> str:
    return digest([
        [rid, resolved_releases[rid].fingerprint, digest(resolved_releases[rid].definition.wire())]
        for rid in topological_releases
    ])


class MetricDependencyPin(Contract):
    """Sealed runtime coordinate & watermark proof for one resolved `metric_ref` child release."""

    node_id: Key
    release_id: Member
    object_id: Key
    version: int = Field(ge=1)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    graph_fingerprint: str = Field(min_length=16, max_length=128)
    unit: str = Field(default="", max_length=40)
    achieved_level: AssuranceLevel
    source_pins: dict[str, str] = Field(default_factory=dict, max_length=64)
    latest_closed_watermark: datetime | None = None
    parent_total: str | None = None

    @model_validator(mode="after")
    def validate_pin(self) -> Self:
        _check_tz_aware(self.latest_closed_watermark, f"依赖指标 {self.node_id} 的 latest_closed_watermark")
        if self.parent_total is not None:
            try:
                exact(number(self.parent_total))
            except Refusal as exc:
                raise ValueError(f"依赖指标 {self.node_id} 的 parent_total 不是合法精确数值：{exc.message}") from None
        return self


class CommonWatermarkClosure(Contract):
    """Cross-source settlement & assurance floor across all pinned `metric_ref` dependencies."""

    parent_release_id: Member
    parent_fingerprint: str = Field(min_length=16, max_length=128)
    period: Period
    as_of: datetime | None = None
    calendar_zone: str = Field(min_length=1, max_length=64)
    dependencies: list[MetricDependencyPin] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    common_watermark: datetime | None = None
    minimum_achieved_level: AssuranceLevel
    incomplete_watermarks: list[Key] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)

    @model_validator(mode="after")
    def validate_closure(self) -> Self:
        _check_tz_aware(self.as_of, "as_of")
        _check_tz_aware(self.common_watermark, "common_watermark")
        seen_nodes: set[str] = set()
        for dep in self.dependencies:
            if dep.node_id in seen_nodes:
                raise ValueError(f"CommonWatermarkClosure 中存在重复依赖节点 {dep.node_id}。")
            seen_nodes.add(dep.node_id)
        min_rank = min(_ASSURANCE_RANK[d.achieved_level] for d in self.dependencies)
        if _ASSURANCE_RANK[self.minimum_achieved_level] != min_rank:
            raise ValueError("minimum_achieved_level 必须严格等于所有依赖指标实际完整度的最小值。")
        missing_wm = sorted(d.node_id for d in self.dependencies if d.latest_closed_watermark is None)
        if sorted(self.incomplete_watermarks) != missing_wm or len(set(self.incomplete_watermarks)) != len(self.incomplete_watermarks):
            raise ValueError("incomplete_watermarks 必须无重复且严格匹配缺少闭合水位的依赖节点集合。")
        if missing_wm:
            if self.common_watermark is not None:
                raise ValueError("存在缺少闭合水位的依赖指标时，common_watermark 必须为 None。")
        else:
            earliest = min(d.latest_closed_watermark.astimezone(UTC) for d in self.dependencies if d.latest_closed_watermark is not None)
            if self.common_watermark is None or self.common_watermark.astimezone(UTC) != earliest:
                raise ValueError("common_watermark 必须严格等于全部依赖指标闭合水位的最早 UTC 时点。")
        return self


class LinkedPlayerGroup(Contract):
    """Coupled C07 formula players replaced atomically so Shapley never visits illegal mixed states."""

    group_id: Key
    member_nodes: list[Key] = Field(min_length=1, max_length=16)
    shared_primitives: list[Key] = Field(default_factory=list, max_length=32)
    reason: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        if len(set(self.member_nodes)) != len(self.member_nodes):
            raise ValueError(f"联动替换组 {self.group_id} 的 member_nodes 不得重复。")
        if len(set(self.shared_primitives)) != len(self.shared_primitives):
            raise ValueError(f"联动替换组 {self.group_id} 的 shared_primitives 不得重复。")
        return self


class MetricDagBundle(Contract):
    """Verified acyclic closure of a composite metric release and all transitive `metric_ref` pins."""

    parent_release: ReleaseWrapperV2
    resolved_releases: dict[Member, ReleaseWrapperV2] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES)
    topological_releases: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)
    linked_player_groups: list[LinkedPlayerGroup] = Field(default_factory=list, max_length=32)
    dependency_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        parent_def = self.parent_release.definition
        parent_rid = self.parent_release.release_id
        parent_oid = parent_def.object_id
        if parent_rid in self.resolved_releases:
            raise ValueError("resolved_releases 不得包含父发布自身，防止自环。")
        if len(set(self.topological_releases)) != len(self.topological_releases):
            raise ValueError("topological_releases 不得包含重复 release_id。")
        if set(self.topological_releases) != set(self.resolved_releases):
            raise ValueError("topological_releases 必须与 resolved_releases 键集严格一致。")
        for rid, rel in self.resolved_releases.items():
            if rid != rel.release_id:
                raise ValueError(f"resolved_releases 键 {rid} 与 release_id {rel.release_id} 不一致。")
            if rel.definition.object_id == parent_oid:
                raise ValueError(f"跨指标依赖链出现与父指标相同的 object_id（{parent_oid}），禁止循环引用。")
            if rel.definition.binding.calendar.zone != parent_def.binding.calendar.zone:
                raise ValueError(
                    f"依赖发布 {rid} 的业务时区 {rel.definition.binding.calendar.zone} "
                    f"与父指标时区 {parent_def.binding.calendar.zone} 不一致。"
                )
            if parent_def.lifecycle == "published":
                if rel.definition.lifecycle != "published":
                    raise ValueError(f"已发布父指标禁止引用草稿状态子发布 {rid}。")
                if (
                    _ASSURANCE_RANK[rel.definition.assurance.minimum_publish_level]
                    < _ASSURANCE_RANK[parent_def.assurance.minimum_publish_level]
                ):
                    raise ValueError(
                        f"已发布父指标要求最低 {parent_def.assurance.minimum_publish_level}，"
                        f"子发布 {rid} 仅为 {rel.definition.assurance.minimum_publish_level}。"
                    )

        # Verify every metric_ref pin, acyclicity, bounded depth, topological order & unit compatibility.
        pos = {rid: idx for idx, rid in enumerate(self.topological_releases)}
        reachable: set[str] = set()
        visiting_rids: set[str] = set()
        visiting_oids: set[str] = set()

        def verify_release(rel: ReleaseWrapperV2, depth: int, *, is_parent: bool) -> str:
            if depth > _MAX_METRIC_DAG_DEPTH:
                raise ValueError(f"跨指标依赖图深度超过上限（{_MAX_METRIC_DAG_DEPTH}）。")
            rid = rel.release_id
            oid = rel.definition.object_id
            if rid in visiting_rids or oid in visiting_oids:
                raise ValueError(f"跨指标依赖图存在循环引用：{rid} ({oid})。")
            visiting_rids.add(rid)
            visiting_oids.add(oid)
            try:
                g = rel.definition
                units: dict[str, str] = {}
                for nid in g.topological_order():
                    if nid in g.operands:
                        op = g.operands[nid]
                        units[nid] = op.unit or (g.glossary.terms[op.measure_term].unit if op.measure_term else "")
                        continue
                    fnode = g.formulas[nid]
                    if fnode.op == "metric_ref":
                        ref = fnode.metric_ref
                        assert ref is not None
                        child = self.resolved_releases.get(ref.release_id)
                        if child is None:
                            raise ValueError(f"指标 {rid} 的节点 {nid} 引用了未解析发布 {ref.release_id}。")
                        if (
                            child.definition.object_id != ref.object_id
                            or child.version != ref.version
                            or child.fingerprint != ref.fingerprint
                        ):
                            raise ValueError(f"指标 {rid} 的节点 {nid} 与固定子发布 {ref.release_id} 的身份/版本/指纹不匹配。")
                        if not is_parent and pos[ref.release_id] >= pos[rid]:
                            raise ValueError(f"topological_releases 顺序无效：{ref.release_id} 必须位于 {rid} 之前。")
                        reachable.add(ref.release_id)
                        child_unit = verify_release(child, depth + 1, is_parent=False)
                        if fnode.unit and child_unit and fnode.unit != child_unit:
                            raise ValueError(
                                f"节点 {nid} 声明单位 {fnode.unit} 与子发布 {ref.release_id} 单位 {child_unit} 不一致。"
                            )
                        units[nid] = fnode.unit or child_unit
                    elif fnode.op in ("add", "subtract"):
                        child_units = {units[c] for c in fnode.inputs}
                        if len(child_units) > 1:
                            raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位（{sorted(child_units)}）。")
                        inferred = next(iter(child_units))
                        if fnode.unit and inferred and fnode.unit != inferred:
                            raise ValueError(f"公式节点 {nid} 单位 {fnode.unit} 与输入推导单位 {inferred} 不一致。")
                        units[nid] = fnode.unit or inferred
                    else:
                        units[nid] = fnode.unit
                derived = units.get(g.output, "") if not g.scalar_only else g.unit
                if g.unit and derived and g.unit != derived:
                    raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与跨指标推导单位 {derived} 不一致。")
                return g.unit or derived
            finally:
                visiting_rids.remove(rid)
                visiting_oids.remove(oid)

        verify_release(self.parent_release, 0, is_parent=True)
        if reachable != set(self.resolved_releases):
            extra = sorted(set(self.resolved_releases) - reachable)
            raise ValueError(f"resolved_releases 包含未被引用的游离发布：{extra}。")

        seen_gids: set[str] = set()
        seen_members: set[str] = set()
        for grp in self.linked_player_groups:
            if grp.group_id in seen_gids:
                raise ValueError(f"存在重复的联动替换组标识 {grp.group_id}。")
            seen_gids.add(grp.group_id)
            overlap = seen_members & set(grp.member_nodes)
            if overlap:
                raise ValueError(f"联动替换组存在重叠节点：{sorted(overlap)}。")
            seen_members.update(grp.member_nodes)

        expected_digest = _metric_dag_digest(self.resolved_releases, self.topological_releases)
        if self.dependency_digest != expected_digest:
            raise ValueError("MetricDagBundle 的 dependency_digest 与解析子发布集合不一致。")
        return self


class CompositeExecutionResultV3(Contract):
    """Sealed multi-metric composite execution reconciling parent output with pinned child proofs."""

    parent_result: ExecutionResultV2
    child_results: dict[Member, ExecutionResultV2] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    watermark_closure: CommonWatermarkClosure
    reused_child_keys: list[str] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def validate_composite_result(self) -> Self:
        parent_rank = _ASSURANCE_RANK[self.parent_result.assurance.achieved_level]
        closure_rank = _ASSURANCE_RANK[self.watermark_closure.minimum_achieved_level]
        if parent_rank > closure_rank:
            raise ValueError("复合指标的完整度等级不得高于任一依赖子指标的实际完整度。")
        expected_rids = {dep.release_id for dep in self.watermark_closure.dependencies}
        if set(self.child_results) != expected_rids:
            raise ValueError("child_results 键集必须与 watermark_closure.dependencies 中的子发布集合一致。")
        for dep in self.watermark_closure.dependencies:
            child = self.child_results[dep.release_id]
            if child.assurance.achieved_level != dep.achieved_level:
                raise ValueError(f"子发布 {dep.release_id} 的实际完整度与 watermark_closure 记录不一致。")
            if dep.parent_total is not None and child.parent_total != dep.parent_total:
                raise ValueError(f"子发布 {dep.release_id} 的 parent_total 与 watermark_closure 记录不一致。")
            child_pins = child.replay_material.get("source_pins")
            if dep.source_pins and child_pins != dep.source_pins:
                raise ValueError(f"子发布 {dep.release_id} 的 source_pins 与 watermark_closure 记录不一致。")
        return self


class AnalysisGoal(Contract):
    """Goal-driven input to the Phase 3 TAE bounded method planner."""

    goal: AnalysisGoalKind
    comparing: StrictBool = False
    groups: list[Key] = Field(default_factory=list, max_length=16)
    preferred_methods: list[Key] = Field(default_factory=list, max_length=16)
    allow_auto_axis: StrictBool = True
    max_plan_nodes: int = Field(default=64, ge=1, le=512)
    max_query_cost: int = Field(default=32, ge=1, le=256)

    @model_validator(mode="after")
    def unique_lists(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("AnalysisGoal.groups 不得重复。")
        if len(set(self.preferred_methods)) != len(self.preferred_methods):
            raise ValueError("AnalysisGoal.preferred_methods 不得重复。")
        if self.goal in ("compare", "locate_drivers", "formula_decompose", "multi_dim_discover") and not self.comparing:
            raise ValueError(f"分析目标 {self.goal} 必须开启 comparing=True。")
        return self


class MethodSpec(Contract):
    """Declarative registry entry describing one mathematical/attribution method."""

    method_id: Key
    operation: Operation
    answers_goals: list[AnalysisGoalKind] = Field(min_length=1, max_length=8)
    required_proofs: list[str] = Field(min_length=1, max_length=16)
    estimated_cost: int = Field(ge=0, le=1000)
    non_causal_limit: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_entries(self) -> Self:
        if len(set(self.answers_goals)) != len(self.answers_goals):
            raise ValueError("MethodSpec.answers_goals 不得重复。")
        if len(set(self.required_proofs)) != len(self.required_proofs):
            raise ValueError("MethodSpec.required_proofs 不得重复。")
        return self


class MethodRejection(Contract):
    """Explicit disclosure explaining why a candidate method was disqualified."""

    method_id: Key
    operation: Operation
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class ObservationReuseRef(Contract):
    """Same-version, same-domain observation reused by the planner without re-reading."""

    observation_id: str = Field(min_length=1, max_length=128)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    side: Literal["target", "reference"]
    groups: list[Key] = Field(default_factory=list, max_length=16)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)


class PlannedMethodStep(Contract):
    """One selected method step inside a bounded TAE plan."""

    step_id: Key
    method_id: Key
    operation: Operation
    required: StrictBool = True
    sides: list[Literal["target", "reference"]] = Field(min_length=1, max_length=2)
    groups: list[Key] = Field(default_factory=list, max_length=16)
    estimated_cost: int = Field(ge=0, le=1000)
    reused_observations: list[ObservationReuseRef] = Field(default_factory=list, max_length=4)
    required_proofs: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.sides)) != len(self.sides):
            raise ValueError("PlannedMethodStep.sides 不得重复。")
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("PlannedMethodStep.groups 不得重复。")
        return self


class AnalysisPlanV3(Contract):
    """Deterministic output of the Phase 3 goal-driven TAE bounded planner."""

    plan_id: str = Field(min_length=16, max_length=128)
    edition: Literal["tae.graph/3.0.0"] = EDITION_V3
    goal: AnalysisGoal
    release_fingerprint: str = Field(min_length=16, max_length=128)
    selected_steps: list[PlannedMethodStep] = Field(default_factory=list, max_length=64)
    rejected_methods: list[MethodRejection] = Field(default_factory=list, max_length=64)
    pruned_dominated: list[Key] = Field(default_factory=list, max_length=64)
    unexplored_branches: list[str] = Field(default_factory=list, max_length=64)
    complete: StrictBool = True

    @model_validator(mode="after")
    def validate_plan_bounds(self) -> Self:
        seen_steps: set[str] = set()
        total_cost = 0
        for step in self.selected_steps:
            if step.step_id in seen_steps:
                raise ValueError(f"AnalysisPlanV3 包含重复 step_id {step.step_id}。")
            seen_steps.add(step.step_id)
            total_cost += step.estimated_cost
            for obs in step.reused_observations:
                if obs.release_fingerprint != self.release_fingerprint:
                    raise ValueError("禁止跨发布版本借用历史观测作为同版复用证明。")
        if len(self.selected_steps) > self.goal.max_plan_nodes:
            raise ValueError("selected_steps 超过 max_plan_nodes 规划上限。")
        if total_cost > self.goal.max_query_cost:
            raise ValueError("selected_steps 预计代价之和超过 max_query_cost 预算上限。")
        if self.unexplored_branches and self.complete:
            raise ValueError("存在未探索分支 unexplored_branches 时，complete 必须为 False。")
        if not self.complete and not self.unexplored_branches:
            raise ValueError("complete=False 时必须列出未探索分支 unexplored_branches。")
        return self


class AxisCandidate(Contract):
    """One authorized, deduplicated analytical role axis discovered from a graph."""

    term_id: Key
    label: Label
    origin: Literal["direct_fact", "static_relation", "temporal_relation"]
    identity_signature: str = Field(min_length=1, max_length=256)
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    fact_coverage: list[Key] = Field(min_length=1, max_length=32)
    eligible: StrictBool = True

    @model_validator(mode="after")
    def unique_facts(self) -> Self:
        if len(set(self.fact_coverage)) != len(self.fact_coverage):
            raise ValueError("AxisCandidate.fact_coverage 不得重复。")
        return self


class AxisRejection(Contract):
    """Explicit disclosure for an excluded candidate dimension axis."""

    term_id: Key
    code: Key
    reason: str = Field(min_length=1, max_length=300)


class AxisDiscoveryResult(Contract):
    """Deterministic common-axis discovery result across facts and composite metrics."""

    common_axes: list[AxisCandidate] = Field(default_factory=list, max_length=64)
    rejected_axes: list[AxisRejection] = Field(default_factory=list, max_length=128)
    selected_axis: Key | None = None
    criterion: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def validate_axes(self) -> Self:
        term_ids: set[str] = set()
        signatures: set[str] = set()
        for axis in self.common_axes:
            if not axis.eligible:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 必须为 eligible=True。")
            if axis.term_id in term_ids:
                raise ValueError(f"common_axes 存在重复词条 {axis.term_id}。")
            if axis.identity_signature in signatures:
                raise ValueError(f"common_axes 存在未去重的等价身份签名 {axis.identity_signature}。")
            term_ids.add(axis.term_id)
            signatures.add(axis.identity_signature)
        for rej in self.rejected_axes:
            if rej.term_id in term_ids:
                raise ValueError(f"维度 {rej.term_id} 不得同时出现在 common_axes 与 rejected_axes。")
        if self.selected_axis is not None and self.selected_axis not in term_ids:
            raise ValueError(f"selected_axis {self.selected_axis} 必须属于 common_axes。")
        return self


class MultiDimCandidate(Contract):
    """One ranked multi-dimensional slice with exact safe absolute-contribution upper bound."""

    candidate_id: str = Field(min_length=16, max_length=128)
    predicate: dict[Key, str] = Field(min_length=1, max_length=16)
    labels: list[str] = Field(min_length=1, max_length=16)
    cells: list[int] = Field(min_length=1, max_length=50000)
    support: list[int] = Field(min_length=2, max_length=2)
    global_net: str
    abs_upper_bound: str
    cancellation_ratio: str = "0"
    rank: int = Field(ge=1)
    reserved_for_cancellation: StrictBool = False
    local: Json | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if len(self.labels) != len(self.predicate):
            raise ValueError("MultiDimCandidate.labels 长度必须与 predicate 键数一致。")
        if len(set(self.cells)) != len(self.cells) or any(c < 0 for c in self.cells):
            raise ValueError("MultiDimCandidate.cells 必须为无重复的非负索引。")
        if any(s < 0 for s in self.support):
            raise ValueError("MultiDimCandidate.support 必须为非负整数。")
        try:
            net = number(self.global_net)
            bound = number(self.abs_upper_bound)
            ratio = number(self.cancellation_ratio)
        except Refusal as exc:
            raise ValueError(f"MultiDimCandidate 数值非法：{exc.message}") from None
        if bound < abs(net):
            raise ValueError("安全绝对贡献上界 abs_upper_bound 不得小于 |global_net|。")
        expected_ratio = (bound - abs(net)) / bound if bound > 0 else Fraction(0)
        if ratio < 0 or ratio > 1 or ratio != expected_ratio:
            raise ValueError("cancellation_ratio 必须严格等于 (abs_upper_bound - |global_net|) / abs_upper_bound。")
        return self


class MultiDimSearchResult(Contract):
    """Honest bounded multi-dim search result preserving marginal-cancellation slices."""

    method: Literal["joint.bounded_abs/2"] = "joint.bounded_abs/2"
    groups: list[Key] = Field(min_length=2, max_length=16)
    unit: str = Field(default="", max_length=40)
    candidates: list[MultiDimCandidate] = Field(default_factory=list, max_length=500)
    searched_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    unvisited_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    marginal_cancellation_reserved: int = Field(default=0, ge=0)
    visited: int = Field(default=0, ge=0)
    unsupported: int = Field(default=0, ge=0)
    eligible: int = Field(default=0, ge=0)
    cutoff_ties: int = Field(default=0, ge=0)
    complete: StrictBool = True
    scope_disclosure: str = Field(min_length=1, max_length=300)
    additive: Literal[False] = False
    coverage: Json | None = None

    @model_validator(mode="after")
    def validate_search_honesty(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("MultiDimSearchResult.groups 不得重复。")
        group_set = set(self.groups)
        for axes in (*self.searched_axes, *self.unvisited_axes):
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("searched_axes 与 unvisited_axes 必须引用合法且不重复的 groups 维度。")
        if self.unvisited_axes and self.complete:
            raise ValueError("存在未访问轴组合 unvisited_axes 时，complete 必须为 False。")
        if not self.complete and "已检查范围内" not in self.scope_disclosure:
            raise ValueError("未穷尽搜索时，scope_disclosure 必须明确标注“已检查范围内”。")
        return self


@runtime_checkable
class MetricDagResolver(Protocol):
    """TSM 3.0 pinned cross-metric DAG compiler & linked player group analyzer."""

    def resolve_dag(
        self, parent: ReleaseWrapperV2, releases: dict[Member, ReleaseWrapperV2]
    ) -> MetricDagBundle:
        ...


@runtime_checkable
class GoalMethodPlanner(Protocol):
    """TAE 3.0 declarative method registry & bounded goal-driven planner."""

    def list_methods(self) -> list[MethodSpec]:
        ...

    def plan_analysis(
        self,
        graph: DefinitionGraph,
        goal: AnalysisGoal,
        *,
        release_fingerprint: str,
        existing_observations: list[ObservationReuseRef] | None = None,
        disabled: tuple[str, ...] = (),
        bundle: MetricDagBundle | None = None,
    ) -> AnalysisPlanV3:
        ...


@runtime_checkable
class AxisDiscoverer(Protocol):
    """TAE 3.0 automatic authorized role-axis discovery protocol."""

    def discover_axes(
        self, graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None
    ) -> AxisDiscoveryResult:
        ...


__all__ = [
    "EDITION_V3",
    "AnalysisGoal",
    "AnalysisGoalKind",
    "AnalysisPlanV3",
    "AxisCandidate",
    "AxisDiscoverer",
    "AxisDiscoveryResult",
    "AxisRejection",
    "CommonWatermarkClosure",
    "CompositeExecutionResultV3",
    "GoalMethodPlanner",
    "LinkedPlayerGroup",
    "MethodRejection",
    "MethodSpec",
    "MetricDagBundle",
    "MetricDagResolver",
    "MetricDependencyPin",
    "MultiDimCandidate",
    "MultiDimSearchResult",
    "ObservationReuseRef",
    "PlannedMethodStep",
]
