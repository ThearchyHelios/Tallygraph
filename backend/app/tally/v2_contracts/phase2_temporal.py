"""Contract 5 (Phase 2): Temporal Joins, RuleLayer Compilation, Bi-Temporal Restatement & Multi-Role Probes.

Strictly additive to Phase 1 frozen contracts (`tsm_ir.py`, `tse_plan.py`, `host_storage.py`, `llm_protocol.py`).
Enforces `docs/tallygraph/core/implementation.md` §2.3, §2.4 & §7 Phase 2 invariants:
- Zero implicit priority override: competing `RuleLayer`s must either explicitly `override` or be proven
  disjoint/equivalent by `tsm/logic.py` MDD, else emit a concrete `RuleConflictWitness`.
- Disjoint gap-free effective-period slicing for mid-period rule transitions (`CompiledRuleSchedule`).
- Pre-aggregation temporal join cardinality & SCD-2 overlap proofs (`TemporalJoinProof`).
- Bi-temporal & qualification restatement separating data revisions (`as_of`) from rule/role qualification
  changes with exact rational conservation (`BiTemporalEvidence` -> `BiTemporalAttributionResult`).
- Budgeted read-only role & temporal active-learning probe contracts.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol, Self, runtime_checkable

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, Json, Key, Member, Period, Refusal, number
from .tse_plan import ExecutionResultV2
from .tsm_ir import DefinitionGraph, PredicateExpr, ReleaseWrapperV2

BiTemporalMode = Literal["ordered_data_first", "ordered_rule_first", "symmetric"]


class RuleConflictWitness(Contract):
    """Formal zero-data MDD conflict proof between two active, non-overriding RuleLayers."""

    left_layer_id: Key
    right_layer_id: Key
    target_scope: Key = "population"
    overlap_window: Period | None = None
    relation: Literal["different", "wider", "narrower", "unknown"]
    witness_description: str = Field(min_length=1, max_length=600)
    overlapping_domain_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def distinct_layers(self) -> Self:
        if self.left_layer_id == self.right_layer_id:
            raise ValueError("规则冲突见证必须涉及两个不同的规则层。")
        return self


class RuleWindowSlice(Contract):
    """One half-open effective sub-window `[period.start, period.end)` with resolved rule predicate."""

    period: Period
    active_layer_ids: list[Key] = Field(default_factory=list, max_length=64)
    overridden_layer_ids: list[Key] = Field(default_factory=list, max_length=64)
    effective_predicate: PredicateExpr | None = None

    @model_validator(mode="after")
    def disjoint_active_and_overridden(self) -> Self:
        if len(set(self.active_layer_ids)) != len(self.active_layer_ids):
            raise ValueError("active_layer_ids 不得重复。")
        if len(set(self.overridden_layer_ids)) != len(self.overridden_layer_ids):
            raise ValueError("overridden_layer_ids 不得重复。")
        if set(self.active_layer_ids) & set(self.overridden_layer_ids):
            raise ValueError("同一规则层在同一时间窗内不能既生效又被完全覆盖。")
        return self


class CompiledRuleSchedule(Contract):
    """Conflict-free, gap-free piecewise rule compilation over a business period."""

    target_scope: Key = "population"
    period: Period
    slices: list[RuleWindowSlice] = Field(min_length=1, max_length=128)
    lowered_predicate: PredicateExpr | None = None
    mdd_proof_digest: str = Field(min_length=16, max_length=128)
    conflicts: list[RuleConflictWitness] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def validate_exact_partition_and_zero_conflicts(self) -> Self:
        if self.conflicts:
            raise ValueError("存在未裁决的规则层冲突，不得产出可执行规则计划。")
        if self.slices[0].period.start != self.period.start or self.slices[-1].period.end != self.period.end:
            raise ValueError("编译后的规则时间切片必须精确覆盖整个请求期间。")
        for prev, curr in zip(self.slices, self.slices[1:]):
            if prev.period.end != curr.period.start:
                raise ValueError("规则时间切片之间存在空洞或重叠。")
        return self


class TemporalJoinProof(Contract):
    """Per-edge TSE runtime proof verifying zero fan-out and zero SCD-2 / as_of interval overlap."""

    edge_id: Key
    role: Key
    temporal_mode: Literal["static", "scd2_interval", "as_of"]
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    cardinality: Literal["1:1", "N:1"]
    to_source_id: Member
    to_table: Member
    to_snapshot_id: Member | None = None
    as_of_applied: datetime | None = None
    input_fact_rows: int = Field(ge=0)
    joined_rows: int = Field(ge=0)
    overlap_violations: int = Field(default=0, ge=0)
    unmatched_rows: int = Field(default=0, ge=0)
    proof_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def enforce_zero_fanout_and_overlap(self) -> Self:
        if self.joined_rows != self.input_fact_rows:
            raise ValueError(
                f"实体关联 {self.edge_id} 导致事实行数变化（{self.input_fact_rows} -> {self.joined_rows}），存在扇出或丢行。"
            )
        if self.overlap_violations > 0:
            raise ValueError(f"时态关联 {self.edge_id} 存在 {self.overlap_violations} 处有效区间或版本重叠冲突。")
        if self.temporal_mode == "as_of" and self.as_of_applied is None:
            raise ValueError("as_of 时态关联证明必须记录实际应用的 as_of_applied 时点。")
        if self.as_of_applied is not None and self.as_of_applied.utcoffset() is None:
            raise ValueError("as_of_applied 必须携带显式时区偏移。")
        return self


class BiTemporalEvidence(Contract):
    """Governed multi-cell observations separating data revision (`as_of`) from rule/qualification change."""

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
        if self.mode == "ordered_data_first" and self.cell_01 is None:
            raise ValueError("ordered_data_first 模式必须提供 cell_01（旧规则 @ 新知识时点）。")
        if self.mode == "ordered_rule_first" and self.cell_10 is None:
            raise ValueError("ordered_rule_first 模式必须提供 cell_10（新规则 @ 旧知识时点）。")
        if self.mode == "symmetric" and (self.cell_01 is None or self.cell_10 is None):
            raise ValueError("symmetric 模式必须同时提供 cell_01 与 cell_10。")
        return self


class BiTemporalAttributionResult(Contract):
    """Exact rational decomposition into data-revision delta vs qualification/rule delta."""

    method: Literal[
        "bitemporal.ordered_data_first/1",
        "bitemporal.ordered_rule_first/1",
        "bitemporal.symmetric/1",
    ]
    period: Period
    as_of_before: datetime
    as_of_after: datetime
    unit: str = Field(default="", max_length=40)
    original_reported: str
    current_restated: str
    total_delta: str
    data_revision_delta: str
    qualification_and_rule_delta: str
    uncertain_items: list[str] = Field(default_factory=list, max_length=32)
    coordinates: dict[str, Json] = Field(default_factory=dict)

    @model_validator(mode="after")
    def verify_exact_conservation(self) -> Self:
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


class RelationProbeSpec(Contract):
    """Read-only budgeted active-learning probe inspecting join cardinality & role ambiguity."""

    fact_table: Member
    dimension_table: Member
    join_keys: list[tuple[Key, Key]] = Field(min_length=1, max_length=8)
    temporal_mode: Literal["static", "scd2_interval", "as_of"] = "static"
    valid_from_col: Key | None = None
    valid_to_col: Key | None = None
    known_at_col: Key | None = None
    fact_day_col: Key | None = None


class TemporalProbeSpec(Contract):
    """Read-only budgeted active-learning probe inspecting fact revision/cancellation & known_at coverage."""

    table: Member
    day_col: Key
    key_cols: list[Key] = Field(min_length=1, max_length=8)
    revision_col: Key | None = None
    cancelled_col: Key | None = None
    known_at_col: Key | None = None
    require_continuous_increments: StrictBool = False


@runtime_checkable
class RuleCompiler(Protocol):
    """TSM 2.2 rule-layer inheritance compiler & zero-data MDD conflict detector."""

    def detect_conflicts(self, graph: DefinitionGraph, *, target_scope: Key = "population") -> list[RuleConflictWitness]:
        ...

    def compile_schedule(
        self, graph: DefinitionGraph, period: Period, *, target_scope: Key = "population"
    ) -> CompiledRuleSchedule:
        ...


@runtime_checkable
class BiTemporalRestater(Protocol):
    """TAE 2.2 bi-temporal restatement & qualification attribution protocol."""

    def restate_bitemporal(self, evidence: BiTemporalEvidence) -> BiTemporalAttributionResult:
        ...
