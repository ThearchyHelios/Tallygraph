"""Contract 5 (Phase 2 — R1-hardened): Bi-Temporal Restatement, Multi-Role Probes & Protocols.

Tier-1 proof models live in `proofs.py` (below `tse_plan.py`) so imports remain strictly acyclic.
This module re-exports those proof types and defines Tier-3 bi-temporal restatement and
active-learning probe contracts.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from pydantic import Field, StrictBool, StringConstraints, model_validator

from ..contracts import Contract, Json, Key, Period, Refusal, digest, exact, number
from ..tsm.binding import Column
from .host_storage import ConsequenceContrast
from .proofs import (
    CompiledRuleSchedule,
    FactAssuranceProof,
    RuleConflictWitness,
    RuleWindowSlice,
    TemporalJoinProof,
)
from .tse_plan import ExecutionResultV2
from .tsm_ir import DefinitionGraph, ReleaseWrapperV2

BiTemporalMode = Literal["ordered_data_first", "ordered_rule_first", "symmetric"]
TableTag = Annotated[str, StringConstraints(pattern=r"^T[1-9]\d*$")]


def _parse_iso_instant(raw: object) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    else:
        raise ValueError("replay_material 缺少合法的 ISO 时点 as_of。")
    if dt.utcoffset() is None:
        raise ValueError("replay_material.as_of 必须携带显式时区偏移。")
    return dt


class BiTemporalEvidence(Contract):
    """Governed multi-cell observations separating data revision (`as_of`) from rule/qualification change.

    Allows pure data revision (`original_release == current_release`, `as_of_before < as_of_after`)
    and pure rule/qualification restatement (`as_of_before == as_of_after`, same `source_pins`),
    while rejecting wrong-purpose, L1, missing-total, mismatched-release, or contradictory duplicate cells.
    """

    original_release: ReleaseWrapperV2
    current_release: ReleaseWrapperV2
    period: Period
    as_of_before: datetime
    as_of_after: datetime
    mode: BiTemporalMode = "ordered_data_first"
    cell_00: ExecutionResultV2
    cell_01: ExecutionResultV2 | None = None
    cell_10: ExecutionResultV2 | None = None
    cell_11: ExecutionResultV2

    @model_validator(mode="after")
    def validate_bitemporal_cells(self) -> Self:
        if self.as_of_before.utcoffset() is None or self.as_of_after.utcoffset() is None:
            raise ValueError("双时间重述的 as_of_before 与 as_of_after 均须携带显式时区偏移。")
        if self.as_of_before > self.as_of_after:
            raise ValueError("as_of_before 不得晚于 as_of_after。")
        if (
            self.original_release.definition.policy.compare == "relative"
            or self.current_release.definition.policy.compare == "relative"
        ):
            raise ValueError("双时间重述分配仅支持绝对量或百分点口径，不支持 relative 相对比较。")
        if self.mode == "ordered_data_first" and self.cell_01 is None:
            raise ValueError("ordered_data_first 模式必须提供 cell_01（旧规则 @ 新知识时点）。")
        if self.mode == "ordered_rule_first" and self.cell_10 is None:
            raise ValueError("ordered_rule_first 模式必须提供 cell_10（新规则 @ 旧知识时点）。")
        if self.mode == "symmetric" and (self.cell_01 is None or self.cell_10 is None):
            raise ValueError("symmetric 模式必须同时提供 cell_01 与 cell_10。")

        expected_cells: dict[str, tuple[ReleaseWrapperV2, datetime, ExecutionResultV2]] = {
            "00": (self.original_release, self.as_of_before, self.cell_00),
            "11": (self.current_release, self.as_of_after, self.cell_11),
        }
        if self.cell_01 is not None:
            expected_cells["01"] = (self.original_release, self.as_of_after, self.cell_01)
        if self.cell_10 is not None:
            expected_cells["10"] = (self.current_release, self.as_of_before, self.cell_10)

        period_wire = self.period.wire()
        shared_domain: tuple[object, object, object] | None = None
        instant_pins: dict[str, str] = {}
        seen_obs_by_release: dict[tuple[str, str, str], tuple[str, dict[str, str]]] = {}
        seen_obs_by_graph: dict[tuple[str, str, str], tuple[str, dict[str, str]]] = {}

        for key, (rel, expected_as_of, cell) in expected_cells.items():
            if cell.parent_total is None:
                raise ValueError(f"单元 cell_{key} 缺少已证母体总值 parent_total。")
            if cell.assurance.achieved_level not in ("L2", "L3"):
                raise ValueError(f"单元 cell_{key} 完整度为 {cell.assurance.achieved_level}，双时间重述仅接受 L2/L3。")
            mat = cell.replay_material
            if mat.get("purpose") != "restate":
                raise ValueError(f"单元 cell_{key} 未经 restate 用途授权。")
            if mat.get("period") != period_wire:
                raise ValueError(f"单元 cell_{key} 的业务期间与请求 period 不一致。")
            if mat.get("release_id") != rel.release_id:
                raise ValueError(f"单元 cell_{key} 的 release_id 与授权发布 {rel.release_id} 不一致。")
            expected_graph_fp = digest(rel.definition.wire())
            if mat.get("graph_fingerprint") != expected_graph_fp:
                raise ValueError(f"单元 cell_{key} 的 graph_fingerprint 与 {rel.release_id} 定义图指纹不一致。")
            if mat.get("release_fingerprint") != rel.fingerprint:
                raise ValueError(f"单元 cell_{key} 的 release_fingerprint 与 {rel.release_id} 发布指纹不一致。")
            cell_as_of = _parse_iso_instant(mat.get("as_of"))
            if cell_as_of != expected_as_of:
                raise ValueError(f"单元 cell_{key} 的 as_of（{cell_as_of.isoformat()}）与期望时点不一致。")
            utc_instant = expected_as_of.astimezone(UTC).isoformat()
            actor_domain = mat.get("actor_domain")
            groups = mat.get("groups")
            scope_filters = mat.get("scope_filters")
            if not isinstance(actor_domain, str) or not actor_domain.strip():
                raise ValueError(f"单元 cell_{key} 缺少 actor_domain。")
            if not isinstance(groups, list):
                raise ValueError(f"单元 cell_{key} 缺少有效的 groups 列表。")
            domain_sig = (actor_domain, tuple(groups), digest(scope_filters))
            if shared_domain is None:
                shared_domain = domain_sig
            elif shared_domain != domain_sig:
                raise ValueError(f"单元 cell_{key} 的 actor_domain / groups / scope_filters 与其他单元不一致。")
            pins = mat.get("source_pins")
            if not isinstance(pins, dict) or not pins:
                raise ValueError(f"单元 cell_{key} 缺少 source_pins。")
            pins_digest = digest(pins)
            if utc_instant in instant_pins and instant_pins[utc_instant] != pins_digest:
                raise ValueError(f"同一 UTC 知识时点（{utc_instant}）下的单元 cell_{key} source_pins 不一致。")
            instant_pins[utc_instant] = pins_digest
            try:
                norm_total = exact(number(cell.parent_total))
                norm_operands = {k: exact(number(v)) for k, v in sorted(cell.parent_operands.items())}
            except Refusal as exc:
                raise ValueError(f"单元 cell_{key} 包含非法数值：{exc.message}") from None
            obs_val = (norm_total, norm_operands)
            rel_obs_key = (rel.fingerprint, utc_instant, pins_digest)
            if rel_obs_key in seen_obs_by_release and seen_obs_by_release[rel_obs_key] != obs_val:
                raise ValueError(f"相同发布、UTC 时点与快照下的单元 cell_{key} 给出了矛盾的观测值。")
            seen_obs_by_release[rel_obs_key] = obs_val
            graph_obs_key = (expected_graph_fp, utc_instant, pins_digest)
            if graph_obs_key in seen_obs_by_graph and seen_obs_by_graph[graph_obs_key] != obs_val:
                raise ValueError(f"相同定义图、UTC 时点与快照下的单元 cell_{key} 给出了矛盾的观测值。")
            seen_obs_by_graph[graph_obs_key] = obs_val
        return self


class BiTemporalAttributionResult(Contract):
    """Exact rational decomposition into data-revision delta vs qualification/rule delta."""

    status: Literal["verified", "insufficient_evidence"] = "verified"
    method: Literal[
        "bitemporal.ordered_data_first/1",
        "bitemporal.ordered_rule_first/1",
        "bitemporal.symmetric/1",
    ]
    period: Period
    as_of_before: datetime
    as_of_after: datetime
    unit: str = Field(default="", max_length=40)
    original_reported: str | None = None
    current_restated: str | None = None
    total_delta: str | None = None
    data_revision_delta: str | None = None
    qualification_and_rule_delta: str | None = None
    uncertain_items: list[str] = Field(default_factory=list, max_length=32)
    coordinates: dict[str, Json] = Field(default_factory=dict)

    @model_validator(mode="after")
    def verify_exact_conservation(self) -> Self:
        if self.as_of_before.utcoffset() is None or self.as_of_after.utcoffset() is None:
            raise ValueError("as_of_before 与 as_of_after 必须携带显式时区偏移。")
        if self.as_of_before > self.as_of_after:
            raise ValueError("as_of_before 不得晚于 as_of_after。")
        if self.status == "insufficient_evidence":
            if not self.uncertain_items:
                raise ValueError("insufficient_evidence 状态必须列出具体的 uncertain_items 缺口说明。")
            if any(
                v is not None
                for v in (self.total_delta, self.data_revision_delta, self.qualification_and_rule_delta)
            ):
                raise ValueError("insufficient_evidence 状态不得出具数值型差额拆解。")
            return self
        if any(
            v is None
            for v in (
                self.original_reported,
                self.current_restated,
                self.total_delta,
                self.data_revision_delta,
                self.qualification_and_rule_delta,
            )
        ):
            raise ValueError("verified 状态的双时间重述必须提供全部 5 项精确数值。")
        try:
            orig = number(self.original_reported)
            curr = number(self.current_restated)
            total = number(self.total_delta)
            data_d = number(self.data_revision_delta)
            rule_d = number(self.qualification_and_rule_delta)
        except Refusal as exc:
            raise ValueError(exc.message) from None
        if curr - orig != total:
            raise ValueError("双时间重述总差额不等于 current_restated - original_reported。")
        if data_d + rule_d != total:
            raise ValueError("数据修订差额与规则/资格变更差额之和未能守恒还原总差额。")
        return self


class JoinKeyPair(Contract):
    """Named key pair (JSON-Schema portable; avoids tuple prefixItems dropped by learn_output)."""

    fact_col: Column
    dim_col: Column


class RelationProbeSpec(Contract):
    """Read-only budgeted active-learning probe inspecting join cardinality & role/temporal ambiguity.

    Uses T-tags only (`table`, `dimension_table`) and catalog-checked `Column` names; NEVER raw SQL.
    `table` matches `learning_checks.py`'s `args['table']` metering field directly.
    """

    table: TableTag
    dimension_table: TableTag
    role: Key
    allow_self_join: StrictBool = False
    join_keys: list[JoinKeyPair] = Field(min_length=1, max_length=8)
    exposed_field: Column | None = None
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    valid_from_col: Column | None = None
    valid_to_col: Column | None = None
    known_at_col: Column | None = None
    dim_revision_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    dim_cancelled_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    fact_day_col: Column | None = None
    fact_known_at_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    fact_key_cols: list[Column] = Field(default_factory=list, max_length=8, exclude_if=lambda v: not v)
    fact_revision_mode: Literal["unique", "latest", "increments"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    fact_revision_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    fact_cancelled_col: Column | None = Field(default=None, exclude_if=lambda v: v is None)
    period: Period | None = None
    as_of: datetime | None = None

    @model_validator(mode="after")
    def validate_probe(self) -> Self:
        if self.table == self.dimension_table and not self.allow_self_join:
            raise ValueError("关联探针指向同一表时必须显式声明 allow_self_join=True。")
        left_cols = [p.fact_col for p in self.join_keys]
        right_cols = [p.dim_col for p in self.join_keys]
        if len(set(left_cols)) != len(left_cols) or len(set(right_cols)) != len(right_cols):
            raise ValueError("关联探针键列不得重复。")
        if len(set(self.fact_key_cols)) != len(self.fact_key_cols):
            raise ValueError("fact_key_cols 不得重复。")
        if self.fact_day_col and self.fact_day_col in self.fact_key_cols:
            raise ValueError("fact_key_cols 不得包含 fact_day_col。")
        if self.fact_revision_mode in ("latest", "increments") and not (self.fact_revision_col and self.fact_key_cols):
            raise ValueError(f"{self.fact_revision_mode} 事实生命周期探针必须同时提供 fact_revision_col 与 fact_key_cols。")
        if self.fact_revision_col and self.fact_revision_mode is None:
            raise ValueError("指定 fact_revision_col 时必须提供 fact_revision_mode。")
        if self.temporal_mode == "scd2_interval":
            if not (self.valid_from_col and self.valid_to_col and self.fact_day_col):
                raise ValueError("scd2_interval 关联探针必须提供 valid_from_col、valid_to_col 与 fact_day_col。")
            if self.valid_from_col == self.valid_to_col:
                raise ValueError("valid_from_col 与 valid_to_col 不得相同。")
            if self.temporal_anchor == "as_of_date" and not self.known_at_col:
                raise ValueError("as_of_date 锚点探针必须提供 known_at_col。")
        elif self.temporal_anchor != "fact_day":
            raise ValueError("仅 scd2_interval 探针支持自定义 temporal_anchor。")
        if self.temporal_mode == "as_of" and not self.known_at_col:
            raise ValueError("as_of 关联探针必须提供 known_at_col。")
        if self.as_of is not None and self.as_of.utcoffset() is None:
            raise ValueError("探针 as_of 必须携带显式时区偏移。")
        return self


class TemporalProbeSpec(Contract):
    """Read-only budgeted active-learning probe inspecting revision/cancellation & known_at coverage."""

    table: TableTag
    day_col: Column
    key_cols: list[Column] = Field(min_length=1, max_length=8)
    revision_mode: Literal["unique", "latest", "increments"] = "latest"
    revision_col: Column | None = None
    cancelled_col: Column | None = None
    known_at_col: Column | None = None
    period: Period | None = None
    as_of: datetime | None = None
    require_continuous_increments: StrictBool = False

    @model_validator(mode="after")
    def validate_lifecycle(self) -> Self:
        if len(set(self.key_cols)) != len(self.key_cols) or self.day_col in self.key_cols:
            raise ValueError("key_cols 不得重复或包含 day_col。")
        if self.revision_mode in ("latest", "increments") and not self.revision_col:
            raise ValueError(f"{self.revision_mode} 生命周期探针必须提供 revision_col。")
        if self.require_continuous_increments and self.revision_mode != "increments":
            raise ValueError("require_continuous_increments 仅适用于 revision_mode='increments'。")
        if self.as_of is not None:
            if self.as_of.utcoffset() is None:
                raise ValueError("探针 as_of 必须携带显式时区偏移。")
            if not self.known_at_col:
                raise ValueError("指定 as_of 时必须提供 known_at_col。")
        return self


class ProbeContrastSummary(Contract):
    """Bounded, sanitized probe receipt returned to AI & ReviewPacket (zero raw secret leakage)."""

    probe_kind: Literal["relation_cardinality", "temporal_coverage"]
    table: TableTag
    diagnostic_mode: Literal["closed", "raw_only"] = Field(
        default="closed", exclude_if=lambda v: v == "closed"
    )
    input_rows: int = Field(ge=0)
    matched_rows: int = Field(default=0, ge=0)
    unmatched_rows: int = Field(default=0, ge=0)
    fanout_keys_count: int = Field(default=0, ge=0)
    overlap_count: int = Field(default=0, ge=0)
    missing_sequence_count: int = Field(default=0, ge=0)
    null_known_at_count: int = Field(default=0, ge=0)
    contrasts: list[ConsequenceContrast] = Field(default_factory=list, max_length=6)


@runtime_checkable
class RuleCompiler(Protocol):
    """TSM 2.2 rule-layer inheritance compiler & zero-data MDD conflict detector."""

    def detect_conflicts(self, graph: DefinitionGraph, *, target_scope: Key = "population") -> list[RuleConflictWitness]:
        ...

    def compile_schedule(
        self, graph: DefinitionGraph, period: Period, *, fact_id: Key, target_scope: Key = "population"
    ) -> CompiledRuleSchedule:
        ...


@runtime_checkable
class BiTemporalRestater(Protocol):
    """TAE 2.2 bi-temporal restatement & qualification attribution protocol."""

    def restate_bitemporal(self, evidence: BiTemporalEvidence) -> BiTemporalAttributionResult:
        ...


__all__ = [
    "BiTemporalAttributionResult",
    "BiTemporalEvidence",
    "BiTemporalMode",
    "BiTemporalRestater",
    "CompiledRuleSchedule",
    "FactAssuranceProof",
    "JoinKeyPair",
    "ProbeContrastSummary",
    "RelationProbeSpec",
    "RuleCompiler",
    "RuleConflictWitness",
    "RuleWindowSlice",
    "TableTag",
    "TemporalJoinProof",
    "TemporalProbeSpec",
]
