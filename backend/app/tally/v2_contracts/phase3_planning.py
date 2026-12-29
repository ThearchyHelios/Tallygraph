"""Contract 6 (Phase 3 — R1-hardened): Cross-Metric DAG, Goal-Driven TAE Planning & Multi-Dim Discovery.

Strictly acyclic Tier-3 contract module (imports only `contracts`, `tsm.binding`, `tsm_ir`, `tse_plan`).
Preserves all Phase 1 (`tae.graph/2.0.0`) and Phase 2 (`tae.graph/2.2.0`) wire shapes & replay bytes.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from fractions import Fraction
from math import prod
from typing import Any, Literal, Protocol, Self, runtime_checkable
from zoneinfo import ZoneInfo

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Operation, Period, Refusal, digest, exact, number
from ..tsm.binding import Calendar
from .tse_plan import ExecutionResultV2
from .tsm_ir import _ASSURANCE_RANK, AssuranceLevel, DefinitionGraph, ReleaseWrapperV2

EDITION_V3 = "tae.graph/3.0.0"
AnalysisGoalKind = Literal["read", "compare", "locate_drivers", "formula_decompose", "multi_dim_discover", "restate"]
_MAX_METRIC_DAG_DEPTH = 16
_MAX_METRIC_RELEASES = 32


def _parse_strict_tz_datetime(raw: Any, field_name: str) -> datetime:
    """Reject numeric/bool Unix epochs, naive datetimes, and UTC-overflow offsets."""
    if isinstance(raw, (bool, int, float)):
        raise ValueError(f"{field_name} 不接受数值或布尔时间戳，请使用带时区的 ISO 8601 字符串。")
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field_name} 不是合法的 ISO 8601 时间戳。") from exc
    else:
        raise ValueError(f"{field_name} 必须是带时区偏移的 ISO 8601 时间戳。")
    if dt.utcoffset() is None:
        raise ValueError(f"{field_name} 必须携带显式时区偏移。")
    try:
        dt.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} 转换为 UTC 时溢出或超出合法范围。") from exc
    return dt


def _calendar_cut_utc(day: date, cal: Calendar) -> datetime:
    zone = ZoneInfo(cal.zone)
    wall = datetime.combine(day, cal.exceptions.get(day, cal.cutoff))
    local = wall.replace(tzinfo=zone, fold=0)
    try:
        utc = local.astimezone(UTC)
        roundtrip = utc.astimezone(zone).replace(tzinfo=None)
    except (ValueError, OverflowError) as exc:
        raise ValueError("业务日历切点超出合法 UTC 范围。") from exc
    if local.utcoffset() != local.replace(fold=1).utcoffset() or roundtrip != wall:
        raise ValueError("业务日历切点存在跳时或重复本地时刻。")
    return utc


def _metric_dag_digest(
    parent_release: ReleaseWrapperV2,
    resolved_releases: dict[str, ReleaseWrapperV2],
    topological_releases: list[str],
) -> str:
    return digest([
        [parent_release.release_id, parent_release.fingerprint, digest(parent_release.definition.wire())],
        *[
            [rid, resolved_releases[rid].fingerprint, digest(resolved_releases[rid].definition.wire())]
            for rid in topological_releases
        ],
    ])


def _unit_map(unit: str) -> dict[str, int]:
    cleaned = unit.strip()
    return {cleaned: 1} if cleaned else {}


def _combine_unit_maps(op: str, maps: list[dict[str, int]]) -> dict[str, int]:
    if op == "multiply":
        out: dict[str, int] = {}
        for m in maps:
            for k, v in m.items():
                out[k] = out.get(k, 0) + v
        return {k: v for k, v in out.items() if v}
    if op == "divide":
        out = dict(maps[0])
        for k, v in maps[1].items():
            out[k] = out.get(k, 0) - v
        return {k: v for k, v in out.items() if v}
    return dict(maps[0]) if maps else {}


class MetricDependencyPin(Contract):
    """Sealed runtime coordinate & watermark proof keyed by unique transitive `release_id`."""

    release_id: Member
    object_id: Key
    version: StrictInt = Field(ge=1)
    release_fingerprint: str = Field(min_length=16, max_length=128)
    graph_fingerprint: str = Field(min_length=16, max_length=128)
    referenced_nodes: list[str] = Field(min_length=1, max_length=64)
    unit: str = Field(default="", max_length=40)
    achieved_level: AssuranceLevel
    source_pins: dict[str, str] = Field(min_length=1, max_length=64)
    latest_closed_watermark: datetime | None = None
    parent_total: str

    @field_validator("latest_closed_watermark", mode="before")
    @classmethod
    def _validate_wm(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "latest_closed_watermark")

    @model_validator(mode="after")
    def validate_pin(self) -> Self:
        if len(set(self.referenced_nodes)) != len(self.referenced_nodes):
            raise ValueError(f"依赖发布 {self.release_id} 的 referenced_nodes 不得重复。")
        for ref in self.referenced_nodes:
            if ":" not in ref or not all(part.strip() for part in ref.split(":", 1)):
                raise ValueError(f"referenced_nodes 条目 {ref!r} 须使用限定格式 '<owner_release_id>:<node_id>'。")
        for sid, pin in self.source_pins.items():
            if not sid.strip() or not pin.strip():
                raise ValueError(f"依赖发布 {self.release_id} 包含空 source_pins 键或值。")
        try:
            exact(number(self.parent_total))
        except Refusal as exc:
            raise ValueError(f"依赖发布 {self.release_id} 的 parent_total 不是合法精确数值：{exc.message}") from None
        return self


class CommonWatermarkClosure(Contract):
    """Cross-source settlement & assurance floor across all unique pinned `metric_ref` releases."""

    parent_release_id: Member
    parent_fingerprint: str = Field(min_length=16, max_length=128)
    period: Period
    as_of: datetime | None = None
    calendar: Calendar = Field(default_factory=Calendar)
    dependencies: list[MetricDependencyPin] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    common_watermark: datetime | None = None
    minimum_achieved_level: AssuranceLevel
    incomplete_watermarks: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)

    @field_validator("as_of", "common_watermark", mode="before")
    @classmethod
    def _validate_dt(cls, v: Any, info: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, info.field_name)

    @model_validator(mode="after")
    def validate_closure(self) -> Self:
        boundary_utc = _calendar_cut_utc(self.period.end, self.calendar)
        as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_rids: set[str] = set()
        for dep in self.dependencies:
            if dep.release_id in seen_rids:
                raise ValueError(f"CommonWatermarkClosure 中存在重复依赖发布 {dep.release_id}。")
            seen_rids.add(dep.release_id)
            if dep.latest_closed_watermark is not None:
                wm_utc = dep.latest_closed_watermark.astimezone(UTC)
                if wm_utc < boundary_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位 {dep.latest_closed_watermark.isoformat()} "
                        f"早于期间截止边界 {boundary_utc.isoformat()}，不能声称该期间已闭合。"
                    )
                if as_of_utc is not None and wm_utc > as_of_utc:
                    raise ValueError(
                        f"依赖发布 {dep.release_id} 的闭合水位晚于知识截止时点 as_of（{as_of_utc.isoformat()}）。"
                    )
        min_rank = min(_ASSURANCE_RANK[d.achieved_level] for d in self.dependencies)
        if _ASSURANCE_RANK[self.minimum_achieved_level] != min_rank:
            raise ValueError("minimum_achieved_level 必须严格等于所有依赖发布实际完整度的最小值。")
        missing_wm = sorted(d.release_id for d in self.dependencies if d.latest_closed_watermark is None)
        if (
            len(set(self.incomplete_watermarks)) != len(self.incomplete_watermarks)
            or sorted(self.incomplete_watermarks) != missing_wm
        ):
            raise ValueError("incomplete_watermarks 必须无重复且严格匹配缺少闭合水位的依赖发布集合。")
        if missing_wm:
            if self.common_watermark is not None:
                raise ValueError("存在缺少闭合水位的依赖发布时，common_watermark 必须为 None。")
        else:
            earliest = min(
                d.latest_closed_watermark.astimezone(UTC)
                for d in self.dependencies
                if d.latest_closed_watermark is not None
            )
            if self.common_watermark is None or self.common_watermark.astimezone(UTC) != earliest:
                raise ValueError("common_watermark 必须严格等于全部依赖发布闭合水位的最早 UTC 时点。")
        return self


class LinkedPlayerGroup(Contract):
    """Coupled C07 formula players replaced atomically so Shapley never visits illegal mixed states."""

    group_id: Key
    member_nodes: list[Key] = Field(min_length=1, max_length=16)
    shared_primitives: list[str] = Field(default_factory=list, max_length=32)
    reason: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def unique_members(self) -> Self:
        if len(set(self.member_nodes)) != len(self.member_nodes):
            raise ValueError(f"联动替换组 {self.group_id} 的 member_nodes 不得重复。")
        if len(set(self.shared_primitives)) != len(self.shared_primitives):
            raise ValueError(f"联动替换组 {self.group_id} 的 shared_primitives 不得重复。")
        return self


class MetricDagBundle(Contract):
    """Verified acyclic closure of a composite metric release and all transitive `metric_ref` pins.

    Cryptographically binds every release's `definition` to its `fingerprint` via either a verified
    production manifest in `release_manifests` (`digest(manifest) == fingerprint` & exact definition)
    or exact standalone graph identity (`fingerprint == digest(definition.wire())`).
    """

    parent_release: ReleaseWrapperV2
    resolved_releases: dict[Member, ReleaseWrapperV2] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES)
    topological_releases: list[Member] = Field(default_factory=list, max_length=_MAX_METRIC_RELEASES)
    release_manifests: dict[Member, Json] = Field(default_factory=dict, max_length=_MAX_METRIC_RELEASES + 1)
    linked_player_groups: list[LinkedPlayerGroup] = Field(default_factory=list, max_length=32)
    dependency_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_dag(self) -> Self:
        parent_def = self.parent_release.definition
        parent_rid = self.parent_release.release_id
        parent_space = self.parent_release.space_id
        if parent_def.space_id != parent_space:
            raise ValueError("父发布的 space_id 与定义图的 space_id 不一致。")
        if parent_rid in self.resolved_releases:
            raise ValueError("resolved_releases 不得包含父发布自身，防止自环。")
        if len(set(self.topological_releases)) != len(self.topological_releases):
            raise ValueError("topological_releases 不得包含重复 release_id。")
        if set(self.topological_releases) != set(self.resolved_releases):
            raise ValueError("topological_releases 必须与 resolved_releases 键集严格一致。")

        all_releases: dict[str, ReleaseWrapperV2] = {parent_rid: self.parent_release, **self.resolved_releases}
        unknown_manifests = sorted(set(self.release_manifests) - set(all_releases))
        if unknown_manifests:
            raise ValueError(f"release_manifests 包含未引用的发布清单：{unknown_manifests}。")

        seen_objects: dict[str, str] = {}
        for rid, rel in all_releases.items():
            if rid != rel.release_id:
                raise ValueError(f"发布键 {rid} 与 release_id {rel.release_id} 不一致。")
            if rel.space_id != parent_space or rel.definition.space_id != parent_space:
                raise ValueError(f"发布 {rid} 的工作空间与父发布 {parent_space} 不一致，禁止跨空间引用。")
            if rel.definition.binding.calendar != parent_def.binding.calendar:
                raise ValueError(f"发布 {rid} 的业务日历与父发布不一致。")
            oid = rel.definition.object_id
            if oid in seen_objects:
                raise ValueError(
                    f"同一业务对象 {oid} 不得在同一依赖图中同时以多个修订出现（{seen_objects[oid]} 与 {rid}）。"
                )
            seen_objects[oid] = rid

            # Cryptographically bind rel.fingerprint to rel.definition.wire()
            def_wire = rel.definition.wire()
            if rid in self.release_manifests:
                manifest = self.release_manifests[rid]
                if not isinstance(manifest, dict) or digest(manifest) != rel.fingerprint:
                    raise ValueError(f"发布 {rid} 的清单摘要与 release.fingerprint 不匹配。")
                if manifest.get("definition") != def_wire:
                    raise ValueError(f"发布 {rid} 的定义图与已签发清单中的 definition 不一致。")
                if manifest.get("release_id") not in (None, rid) or manifest.get("version") not in (None, rel.version):
                    raise ValueError(f"发布 {rid} 的清单元数据与 release_id/version 不一致。")
            elif rel.fingerprint != digest(def_wire):
                raise ValueError(
                    f"发布 {rid} 缺少受信任清单证明且 fingerprint 不等于 definition 规范摘要，禁止替换定义图。"
                )

        # Single O(V + E) topological pass over children, then parent.
        pos = {rid: idx for idx, rid in enumerate(self.topological_releases)}
        depths: dict[str, int] = {}
        unit_maps: dict[str, dict[str, int]] = {}
        unit_labels: dict[str, str] = {}
        direct_edges: dict[str, list[tuple[str, str]]] = {}
        reachable: set[str] = set()

        for rid in [*self.topological_releases, parent_rid]:
            is_parent = rid == parent_rid
            rel = all_releases[rid]
            g = rel.definition
            direct_edges[rid] = []
            if g.scalar_only:
                depths[rid] = 0
                unit_labels[rid] = g.unit
                unit_maps[rid] = _unit_map(g.unit)
                continue

            node_maps: dict[str, dict[str, int]] = {}
            node_labels: dict[str, str] = {}
            max_child_depth = -1

            for nid in g.topological_order():
                if nid in g.operands:
                    op = g.operands[nid]
                    lbl = op.unit or (g.glossary.terms[op.measure_term].unit if op.measure_term else "")
                    node_labels[nid] = lbl
                    node_maps[nid] = _unit_map(lbl)
                    continue
                fnode = g.formulas[nid]
                if fnode.op == "constant":
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = _unit_map(fnode.unit)
                elif fnode.op == "metric_ref":
                    ref = fnode.metric_ref
                    assert ref is not None
                    child = self.resolved_releases.get(ref.release_id)
                    if child is None:
                        raise ValueError(f"发布 {rid} 的节点 {nid} 引用了未解析发布 {ref.release_id}。")
                    if (
                        child.definition.object_id != ref.object_id
                        or child.version != ref.version
                        or child.fingerprint != ref.fingerprint
                    ):
                        raise ValueError(f"发布 {rid} 的节点 {nid} 与固定子发布 {ref.release_id} 身份/版本/指纹不匹配。")
                    if not is_parent and pos[ref.release_id] >= pos[rid]:
                        raise ValueError(f"topological_releases 顺序无效：{ref.release_id} 必须位于 {rid} 之前。")
                    # Enforce lifecycle & assurance floor on EVERY edge (owner -> child)!
                    if g.lifecycle == "published":
                        if child.definition.lifecycle != "published":
                            raise ValueError(f"已发布指标 {rid} 禁止引用草稿状态子发布 {ref.release_id}。")
                        if (
                            _ASSURANCE_RANK[child.definition.assurance.minimum_publish_level]
                            < _ASSURANCE_RANK[g.assurance.minimum_publish_level]
                        ):
                            raise ValueError(
                                f"已发布指标 {rid} 要求最低 {g.assurance.minimum_publish_level}，"
                                f"子发布 {ref.release_id} 仅为 {child.definition.assurance.minimum_publish_level}。"
                            )
                    direct_edges[rid].append((nid, ref.release_id))
                    max_child_depth = max(max_child_depth, depths[ref.release_id])
                    child_lbl = unit_labels[ref.release_id]
                    if fnode.unit and child_lbl and fnode.unit != child_lbl:
                        raise ValueError(f"节点 {nid} 声明单位 {fnode.unit} 与子发布 {ref.release_id} 单位 {child_lbl} 不一致。")
                    node_labels[nid] = fnode.unit or child_lbl
                    node_maps[nid] = _unit_map(fnode.unit) if fnode.unit else dict(unit_maps[ref.release_id])
                elif fnode.op in ("add", "subtract"):
                    in_maps = [node_maps[c] for c in fnode.inputs]
                    first_map = in_maps[0]
                    if any(m != first_map for m in in_maps[1:]):
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位量纲（{in_maps}）。")
                    in_lbls = {node_labels[c] for c in fnode.inputs if node_labels[c]}
                    if len(in_lbls) > 1:
                        raise ValueError(f"跨指标公式节点 {nid} 禁止直接加减不同单位（{sorted(in_lbls)}）。")
                    inferred_lbl = next(iter(in_lbls), "")
                    if fnode.unit and inferred_lbl and fnode.unit != inferred_lbl:
                        raise ValueError(f"公式节点 {nid} 单位 {fnode.unit} 与推导单位 {inferred_lbl} 不一致。")
                    node_labels[nid] = fnode.unit or inferred_lbl
                    node_maps[nid] = _unit_map(fnode.unit) if fnode.unit else dict(first_map)
                else:
                    combined = _combine_unit_maps(fnode.op, [node_maps[c] for c in fnode.inputs])
                    node_labels[nid] = fnode.unit
                    node_maps[nid] = _unit_map(fnode.unit) if fnode.unit else combined

            depths[rid] = max_child_depth + 1 if max_child_depth >= 0 else 0
            if depths[rid] > _MAX_METRIC_DAG_DEPTH:
                raise ValueError(f"跨指标依赖图深度（{depths[rid]}）超过上限（{_MAX_METRIC_DAG_DEPTH}）。")
            derived_lbl = node_labels[g.output]
            if g.unit and derived_lbl and g.unit != derived_lbl:
                raise ValueError(f"发布 {rid} 的输出单位 {g.unit} 与跨指标推导单位 {derived_lbl} 不一致。")
            unit_labels[rid] = g.unit or derived_lbl
            unit_maps[rid] = _unit_map(g.unit) if g.unit else node_maps[g.output]

        # Exact reachability from parent_release (linear BFS)
        stack = [child_rid for _, child_rid in direct_edges[parent_rid]]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(child_rid for _, child_rid in direct_edges[cur])
        if reachable != set(self.resolved_releases):
            extra = sorted(set(self.resolved_releases) - reachable)
            raise ValueError(f"resolved_releases 包含未被引用的游离发布：{extra}。")

        # Validate linked_player_groups against actual parent nodes & DAG primitives
        valid_parent_nodes = set(parent_def.operands) | set(parent_def.formulas)
        valid_primitives = (
            set(parent_def.operands)
            | {nid for nid, fn in parent_def.formulas.items() if fn.op == "metric_ref"}
            | set(self.resolved_releases)
            | {f"{rid}:{oid}" for rid, rel in self.resolved_releases.items() for oid in rel.definition.operands}
        )
        seen_gids: set[str] = set()
        seen_members: set[str] = set()
        for grp in self.linked_player_groups:
            if grp.group_id in seen_gids:
                raise ValueError(f"存在重复的联动替换组标识 {grp.group_id}。")
            seen_gids.add(grp.group_id)
            unknown_nodes = sorted(set(grp.member_nodes) - valid_parent_nodes)
            if unknown_nodes:
                raise ValueError(f"联动替换组 {grp.group_id} 包含父图中不存在的节点：{unknown_nodes}。")
            unknown_prims = sorted(set(grp.shared_primitives) - valid_primitives)
            if unknown_prims:
                raise ValueError(f"联动替换组 {grp.group_id} 包含不存在的共享原语：{unknown_prims}。")
            overlap = seen_members & set(grp.member_nodes)
            if overlap:
                raise ValueError(f"联动替换组存在重叠节点：{sorted(overlap)}。")
            seen_members.update(grp.member_nodes)

        expected_digest = _metric_dag_digest(self.parent_release, self.resolved_releases, self.topological_releases)
        if self.dependency_digest != expected_digest:
            raise ValueError("MetricDagBundle 的 dependency_digest 与父及解析子发布集合不一致。")
        return self


class CompositeExecutionResultV3(Contract):
    """Sealed multi-metric composite execution cryptographically reconciled against its MetricDagBundle."""

    dag: MetricDagBundle
    parent_result: ExecutionResultV2
    child_results: dict[Member, ExecutionResultV2] = Field(min_length=1, max_length=_MAX_METRIC_RELEASES)
    watermark_closure: CommonWatermarkClosure
    reused_child_aliases: dict[str, Member] = Field(default_factory=dict, max_length=128)

    @model_validator(mode="after")
    def validate_composite_result(self) -> Self:
        parent_rel = self.dag.parent_release
        parent_def = parent_rel.definition
        closure = self.watermark_closure
        if closure.parent_release_id != parent_rel.release_id or closure.parent_fingerprint != parent_rel.fingerprint:
            raise ValueError("watermark_closure 的父发布坐标与 MetricDagBundle 不一致。")
        if closure.calendar != parent_def.binding.calendar:
            raise ValueError("watermark_closure 的业务日历与父发布不一致。")

        expected_rids = set(self.dag.topological_releases)
        if {d.release_id for d in closure.dependencies} != expected_rids or set(self.child_results) != expected_rids:
            raise ValueError("watermark_closure、child_results 与 MetricDagBundle 的依赖子发布集合必须完全一致。")

        if self.parent_result.parent_total is None:
            raise ValueError("复合指标 parent_result 必须提供已证 parent_total。")
        try:
            parent_total_exact = exact(number(self.parent_result.parent_total))
        except Refusal as exc:
            raise ValueError(f"复合指标 parent_total 非法：{exc.message}") from None

        parent_rank = _ASSURANCE_RANK[self.parent_result.assurance.achieved_level]
        closure_rank = _ASSURANCE_RANK[closure.minimum_achieved_level]
        if parent_rank > closure_rank:
            raise ValueError("复合指标的完整度等级不得高于任一依赖子指标的实际完整度。")

        pmat = self.parent_result.replay_material
        p_actor = pmat.get("actor_domain")
        p_groups = pmat.get("groups")
        p_pins = pmat.get("source_pins")
        if not isinstance(p_actor, str) or not p_actor.strip():
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 actor_domain。")
        if not isinstance(p_groups, list):
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 groups。")
        if not isinstance(p_pins, dict) or not p_pins:
            raise ValueError("复合指标 parent_result.replay_material 缺少有效 source_pins。")
        if pmat.get("period") != closure.period.wire():
            raise ValueError("复合指标 parent_result 的期间与 watermark_closure 不一致。")
        if pmat.get("release_id") != parent_rel.release_id or pmat.get("release_fingerprint") != parent_rel.fingerprint:
            raise ValueError("复合指标 parent_result 的发布身份与 MetricDagBundle 不一致。")
        if pmat.get("graph_fingerprint") != digest(parent_def.wire()):
            raise ValueError("复合指标 parent_result 的 graph_fingerprint 与父定义图不一致。")
        p_as_of = None if pmat.get("as_of") is None else _parse_strict_tz_datetime(pmat.get("as_of"), "parent.as_of")
        if (p_as_of is None) != (closure.as_of is None) or (
            p_as_of is not None and closure.as_of is not None and p_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
        ):
            raise ValueError("复合指标 parent_result 的 as_of 与 watermark_closure 不一致。")

        # Build exact qualified edge table from DAG to verify referenced_nodes & reused_child_aliases.
        edges_by_target: dict[str, set[str]] = {rid: set() for rid in expected_rids}
        all_alias_map: dict[str, str] = {}
        for owner_rid, owner_rel in [(parent_rel.release_id, parent_rel), *self.dag.resolved_releases.items()]:
            if owner_rel.definition.scalar_only:
                continue
            for nid, fn in owner_rel.definition.formulas.items():
                if fn.op == "metric_ref" and fn.metric_ref is not None:
                    qnode = f"{owner_rid}:{nid}"
                    edges_by_target[fn.metric_ref.release_id].add(qnode)
                    all_alias_map[qnode] = fn.metric_ref.release_id

        child_pin_union: dict[str, str] = {}
        child_totals: dict[str, Fraction] = {}
        for dep in closure.dependencies:
            rid = dep.release_id
            rel = self.dag.resolved_releases[rid]
            child = self.child_results[rid]
            if (
                dep.object_id != rel.definition.object_id
                or dep.version != rel.version
                or dep.release_fingerprint != rel.fingerprint
                or dep.graph_fingerprint != digest(rel.definition.wire())
            ):
                raise ValueError(f"依赖凭据 {rid} 与 MetricDagBundle 中的子发布身份/图摘要不匹配。")
            if set(dep.referenced_nodes) != edges_by_target[rid]:
                raise ValueError(f"依赖凭据 {rid} 的 referenced_nodes 与 DAG 实际引用边不一致。")
            if child.assurance.achieved_level != dep.achieved_level:
                raise ValueError(f"子发布 {rid} 的实际完整度与 watermark_closure 记录不一致。")
            if child.parent_total is None:
                raise ValueError(f"子发布 {rid} 缺少已证 parent_total。")
            child_val = number(child.parent_total)
            if exact(child_val) != exact(number(dep.parent_total)):
                raise ValueError(f"子发布 {rid} 的 parent_total 与 watermark_closure 记录不一致。")
            child_totals[rid] = child_val

            cmat = child.replay_material
            if (
                cmat.get("release_id") != rid
                or cmat.get("release_fingerprint") != rel.fingerprint
                or cmat.get("graph_fingerprint") != dep.graph_fingerprint
            ):
                raise ValueError(f"子发布 {rid} 的 replay_material 身份与 MetricDagBundle 不一致。")
            if cmat.get("period") != closure.period.wire():
                raise ValueError(f"子发布 {rid} 的期间与 watermark_closure 不一致。")
            if cmat.get("actor_domain") != p_actor or cmat.get("groups") != p_groups:
                raise ValueError(f"子发布 {rid} 的 actor_domain 或 groups 与父结果不一致。")
            c_as_of = None if cmat.get("as_of") is None else _parse_strict_tz_datetime(cmat.get("as_of"), f"{rid}.as_of")
            if (c_as_of is None) != (closure.as_of is None) or (
                c_as_of is not None and closure.as_of is not None and c_as_of.astimezone(UTC) != closure.as_of.astimezone(UTC)
            ):
                raise ValueError(f"子发布 {rid} 的 as_of 与 watermark_closure 不一致。")
            cpins = cmat.get("source_pins")
            if not isinstance(cpins, dict) or cpins != dep.source_pins:
                raise ValueError(f"子发布 {rid} 的 source_pins 与 watermark_closure 记录不一致。")
            for sid, pin in cpins.items():
                if sid in child_pin_union and child_pin_union[sid] != pin:
                    raise ValueError(f"跨子发布共享来源 {sid} 的 source_pin 存在冲突。")
                child_pin_union[sid] = pin

        for sid, pin in child_pin_union.items():
            if p_pins.get(sid) != pin:
                raise ValueError(f"父结果 source_pins 缺少或冲突于子发布来源 {sid}。")

        for alias_node, target_rid in self.reused_child_aliases.items():
            if all_alias_map.get(alias_node) != target_rid:
                raise ValueError(f"reused_child_aliases 条目 {alias_node}->{target_rid} 与 DAG 引用边不符。")

        # Verify parent formula arithmetic reconciles exactly against child totals + local parent_operands.
        if not parent_def.scalar_only:
            vals: dict[str, Fraction] = {}
            for oid in parent_def.operands:
                if oid not in self.parent_result.parent_operands:
                    raise ValueError(f"混合复合指标 parent_result 缺少局部操作数 {oid} 的父值。")
                vals[oid] = number(self.parent_result.parent_operands[oid])
            for nid in parent_def.topological_order():
                if nid in vals:
                    continue
                fn = parent_def.formulas[nid]
                if fn.op == "metric_ref":
                    assert fn.metric_ref is not None
                    vals[nid] = child_totals[fn.metric_ref.release_id]
                elif fn.op == "constant":
                    vals[nid] = number(fn.constant_value)
                else:
                    terms = [vals[c] for c in fn.inputs]
                    if fn.op == "add":
                        vals[nid] = sum(terms, Fraction())
                    elif fn.op == "subtract":
                        vals[nid] = terms[0] - terms[1]
                    elif fn.op == "multiply":
                        vals[nid] = prod(terms, start=Fraction(1))
                    elif fn.op == "divide":
                        legal = terms[1] > 0 if fn.denominator == "positive" else terms[1] != 0
                        if not legal:
                            raise ValueError(f"复合指标父公式节点 {nid} 分母不满足适用域。")
                        vals[nid] = terms[0] / terms[1]
            if exact(vals[parent_def.output]) != parent_total_exact:
                raise ValueError("复合指标 parent_total 与子发布及局部操作数精确公式重算结果不一致。")
        return self


class AnalysisGoal(Contract):
    """Goal-driven input to the Phase 3 TAE bounded method planner."""

    goal: AnalysisGoalKind
    comparing: StrictBool = False
    groups: list[Key] = Field(default_factory=list, max_length=16)
    preferred_methods: list[Key] = Field(default_factory=list, max_length=16)
    allow_auto_axis: StrictBool = True
    max_plan_nodes: StrictInt = Field(default=64, ge=1, le=512)
    max_query_cost: StrictInt = Field(default=32, ge=1, le=256)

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
    estimated_cost: StrictInt = Field(ge=0, le=1000)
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
    period: Period
    as_of: datetime | None = None
    groups: list[Key] = Field(default_factory=list, max_length=16)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def unique_groups(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("ObservationReuseRef.groups 不得重复。")
        return self


class PlannedMethodStep(Contract):
    """One selected method step inside a bounded TAE plan."""

    step_id: Key
    method_id: Key
    operation: Operation
    required: StrictBool = True
    sides: list[Literal["target", "reference"]] = Field(min_length=1, max_length=2)
    groups: list[Key] = Field(default_factory=list, max_length=16)
    estimated_cost: StrictInt = Field(ge=0, le=1000)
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
    """Deterministic output of the Phase 3 goal-driven TAE bounded planner bound to exact coordinates."""

    plan_id: str = Field(min_length=16, max_length=128)
    edition: Literal["tae.graph/3.0.0"] = EDITION_V3
    goal: AnalysisGoal
    release_fingerprint: str = Field(min_length=16, max_length=128)
    actor_domain: str = Field(min_length=1, max_length=256)
    source_pins_digest: str = Field(min_length=16, max_length=128)
    period: Period
    reference_period: Period | None = None
    as_of: datetime | None = None
    selected_steps: list[PlannedMethodStep] = Field(default_factory=list, max_length=64)
    rejected_methods: list[MethodRejection] = Field(default_factory=list, max_length=64)
    pruned_dominated: list[Key] = Field(default_factory=list, max_length=64)
    unexplored_branches: list[str] = Field(default_factory=list, max_length=64)
    explored_nodes: StrictInt = Field(default=0, ge=0)
    explored_cost: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True

    @field_validator("as_of", mode="before")
    @classmethod
    def _validate_as_of(cls, v: Any) -> datetime | None:
        return None if v is None else _parse_strict_tz_datetime(v, "as_of")

    @model_validator(mode="after")
    def validate_plan_bounds(self) -> Self:
        if self.goal.comparing and self.reference_period is None:
            raise ValueError("comparing=True 的分析计划必须绑定 reference_period。")
        if not self.goal.comparing and self.reference_period is not None:
            raise ValueError("comparing=False 的分析计划不得携带 reference_period。")

        plan_as_of_utc = self.as_of.astimezone(UTC) if self.as_of is not None else None
        seen_steps: set[str] = set()
        seen_obs_coords: dict[str, tuple[Any, ...]] = {}
        total_cost = 0
        for step in self.selected_steps:
            if step.step_id in seen_steps:
                raise ValueError(f"AnalysisPlanV3 包含重复 step_id {step.step_id}。")
            seen_steps.add(step.step_id)
            if not self.goal.comparing and "reference" in step.sides:
                raise ValueError("非比较计划不得包含 reference 端点步骤。")
            total_cost += step.estimated_cost
            seen_obs_sides: set[str] = set()
            for obs in step.reused_observations:
                if obs.release_fingerprint != self.release_fingerprint:
                    raise ValueError("禁止跨发布版本借用历史观测作为同版复用证明。")
                if obs.actor_domain != self.actor_domain:
                    raise ValueError("禁止跨主体授权域复用观测证明。")
                if obs.source_pins_digest != self.source_pins_digest:
                    raise ValueError("禁止跨来源快照复用观测证明。")
                if obs.side not in step.sides:
                    raise ValueError(f"步骤 {step.step_id} 复用了不在 step.sides 中的端点 {obs.side}。")
                if obs.side in seen_obs_sides:
                    raise ValueError(f"步骤 {step.step_id} 对同一端点 {obs.side} 重复声明复用观测。")
                seen_obs_sides.add(obs.side)
                if obs.groups != step.groups:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的分组维度与步骤不一致。")
                expected_period = self.reference_period if obs.side == "reference" else self.period
                if obs.period != expected_period:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的业务期间与端点期间不一致。")
                obs_as_of_utc = obs.as_of.astimezone(UTC) if obs.as_of is not None else None
                if obs_as_of_utc != plan_as_of_utc:
                    raise ValueError(f"步骤 {step.step_id} 复用观测的 as_of 时点与计划不一致。")
                coords = (obs.release_fingerprint, obs.actor_domain, obs.source_pins_digest, obs.side,
                          obs.period.wire(), obs_as_of_utc, tuple(obs.groups))
                if obs.observation_id in seen_obs_coords and seen_obs_coords[obs.observation_id] != coords:
                    raise ValueError(f"观测标识 {obs.observation_id} 在计划中绑定了相互冲突的坐标。")
                seen_obs_coords[obs.observation_id] = coords

        effective_nodes = max(self.explored_nodes, len(self.selected_steps))
        effective_cost = max(self.explored_cost, total_cost)
        if self.explored_nodes and self.explored_nodes < len(self.selected_steps):
            raise ValueError("explored_nodes 不得小于 selected_steps 数量。")
        if self.explored_cost and self.explored_cost < total_cost:
            raise ValueError("explored_cost 不得小于 selected_steps 预计代价之和。")
        if effective_nodes > self.goal.max_plan_nodes:
            raise ValueError("规划节点数超过 max_plan_nodes 规划上限。")
        if effective_cost > self.goal.max_query_cost:
            raise ValueError("规划代价之和超过 max_query_cost 预算上限。")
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

    required_facts: list[Key] = Field(default_factory=list, max_length=64)
    common_axes: list[AxisCandidate] = Field(default_factory=list, max_length=64)
    rejected_axes: list[AxisRejection] = Field(default_factory=list, max_length=128)
    selected_axis: Key | None = None
    criterion: str = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def validate_axes(self) -> Self:
        if len(set(self.required_facts)) != len(self.required_facts):
            raise ValueError("required_facts 不得重复。")
        term_ids: set[str] = set()
        signatures: set[str] = set()
        shared_coverage: set[str] | None = set(self.required_facts) if self.required_facts else None
        for axis in self.common_axes:
            if not axis.eligible:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 必须为 eligible=True。")
            if axis.term_id in term_ids:
                raise ValueError(f"common_axes 存在重复词条 {axis.term_id}。")
            if axis.identity_signature in signatures:
                raise ValueError(f"common_axes 存在未去重的等价身份签名 {axis.identity_signature}。")
            cov = set(axis.fact_coverage)
            if self.required_facts and not set(self.required_facts) <= cov:
                raise ValueError(f"公共轴 {axis.term_id} 未覆盖全部必需事实 {self.required_facts}。")
            if shared_coverage is None:
                shared_coverage = cov
            elif not self.required_facts and cov != shared_coverage:
                raise ValueError(f"common_axes 中的轴 {axis.term_id} 事实覆盖域与其他公共轴不一致。")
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
    cells: list[StrictInt] = Field(min_length=1, max_length=50000)
    support: list[StrictInt] = Field(min_length=2, max_length=2)
    global_net: str
    abs_upper_bound: str
    cancellation_ratio: str = "0"
    rank: StrictInt = Field(ge=1)
    reserved_for_cancellation: StrictBool = False
    local: Json | None = None

    @model_validator(mode="after")
    def validate_bounds(self) -> Self:
        if len(self.labels) != len(self.predicate):
            raise ValueError("MultiDimCandidate.labels 长度必须与 predicate 键数一致。")
        if len(set(self.cells)) != len(self.cells) or any(c < 0 for c in self.cells):
            raise ValueError("MultiDimCandidate.cells 必须为无重复的非负整数索引。")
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
        if len(self.cells) == 1:
            if bound != abs(net) or ratio != 0 or self.reserved_for_cancellation:
                raise ValueError("单格切片不可能发生子格正负抵消，abs_upper_bound 须等于 |global_net| 且不可标记抵消保留。")
        expected_ratio = (bound - abs(net)) / bound if bound > 0 else Fraction(0)
        if ratio < 0 or ratio > 1 or ratio != expected_ratio:
            raise ValueError("cancellation_ratio 必须严格等于 (abs_upper_bound - |global_net|) / abs_upper_bound。")
        return self


class MultiDimSearchResult(Contract):
    """Honest bounded multi-dim search result preserving marginal-cancellation slices."""

    method: Literal["joint.bounded_abs/2"] = "joint.bounded_abs/2"
    groups: list[Key] = Field(min_length=2, max_length=16)
    unit: str = Field(default="", max_length=40)
    total_cells: StrictInt = Field(default=0, ge=0)
    candidates: list[MultiDimCandidate] = Field(default_factory=list, max_length=500)
    searched_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    unvisited_axes: list[list[Key]] = Field(default_factory=list, max_length=512)
    marginal_cancellation_reserved: StrictInt = Field(default=0, ge=0)
    visited: StrictInt = Field(default=0, ge=0)
    unsupported: StrictInt = Field(default=0, ge=0)
    eligible: StrictInt = Field(default=0, ge=0)
    cutoff_ties: StrictInt = Field(default=0, ge=0)
    complete: StrictBool = True
    scope_disclosure: str = Field(min_length=1, max_length=300)
    search_scope: Literal["global"] = "global"
    additive: Literal[False] = False
    coverage: Json | None = None

    @model_validator(mode="after")
    def validate_search_honesty(self) -> Self:
        if len(set(self.groups)) != len(self.groups):
            raise ValueError("MultiDimSearchResult.groups 不得重复。")
        group_set = set(self.groups)
        searched_set: set[tuple[str, ...]] = set()
        for axes in self.searched_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("searched_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in searched_set:
                raise ValueError(f"searched_axes 包含重复轴组合 {axes}。")
            searched_set.add(sig)
        unvisited_set: set[tuple[str, ...]] = set()
        for axes in self.unvisited_axes:
            if not axes or len(set(axes)) != len(axes) or not set(axes) <= group_set:
                raise ValueError("unvisited_axes 必须引用合法且不重复的 groups 维度。")
            sig = tuple(sorted(axes))
            if sig in unvisited_set or sig in searched_set:
                raise ValueError(f"unvisited_axes 存在重复或与 searched_axes 重叠的轴组合 {axes}。")
            unvisited_set.add(sig)

        if self.visited < self.unsupported + self.eligible:
            raise ValueError("visited 必须大于等于 unsupported + eligible。")
        if len(self.candidates) > self.eligible:
            raise ValueError("返回候选数 candidates 不得超过 eligible。")
        if self.cutoff_ties > max(0, self.eligible - len(self.candidates)):
            raise ValueError("cutoff_ties 不得超过被截断的合格候选数。")
        reserved_in_out = sum(1 for c in self.candidates if c.reserved_for_cancellation)
        if self.marginal_cancellation_reserved < reserved_in_out or self.marginal_cancellation_reserved > self.visited:
            raise ValueError("marginal_cancellation_reserved 计数与候选及已访问桶数不一致。")

        if self.unvisited_axes and self.complete:
            raise ValueError("存在未访问轴组合 unvisited_axes 时，complete 必须为 False。")
        if self.complete and not self.searched_axes:
            raise ValueError("complete=True 时必须至少记录一个已搜索轴组合 searched_axes。")
        if self.total_cells > 0 and self.complete and self.visited == 0:
            raise ValueError("非空联合格在 complete=True 时 visited 不得为 0。")
        if self.total_cells == 0 and self.candidates:
            raise ValueError("total_cells=0 时不得返回候选切片。")
        if not self.complete and "已检查范围内" not in self.scope_disclosure:
            raise ValueError("未穷尽搜索时，scope_disclosure 必须明确标注“已检查范围内”。")

        all_covered: set[int] = set()
        for cand in self.candidates:
            sig = tuple(sorted(cand.predicate.keys()))
            if sig not in searched_set:
                raise ValueError(f"候选切片 {cand.candidate_id} 的维度组合不在 searched_axes 中。")
            if self.total_cells > 0 and any(idx >= self.total_cells for idx in cand.cells):
                raise ValueError(f"候选切片 {cand.candidate_id} 包含越界联合格索引。")
            all_covered.update(cand.cells)
        if self.candidates:
            if not isinstance(self.coverage, dict) or self.coverage.get("basis") != "global":
                raise ValueError("存在候选切片时必须提供 basis='global' 的覆盖与重叠核算 coverage。")
            if self.coverage.get("covered") != sorted(all_covered):
                raise ValueError("coverage.covered 必须严格等于所有返回候选切片的联合格并集。")
        return self


@runtime_checkable
class MetricDagResolver(Protocol):
    """TSM 3.0 pinned cross-metric DAG compiler & linked player group analyzer."""

    def resolve_dag(
        self,
        parent: ReleaseWrapperV2,
        releases: dict[Member, ReleaseWrapperV2],
        *,
        release_manifests: dict[Member, Json] | None = None,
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
        actor_domain: str,
        source_pins_digest: str,
        period: Period,
        reference_period: Period | None = None,
        as_of: datetime | None = None,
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
