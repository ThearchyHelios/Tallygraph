"""Tier-1 Proof & Rule-Schedule Contracts (below `tse_plan.py` to keep contract imports strictly acyclic).

Imports ONLY `contracts` and `tsm_ir` — never `tse_plan`, `host_storage`, or `phase2_temporal`.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Self

from pydantic import Field, model_validator

from ..contracts import Contract, Json, Key, Member, Period
from .tsm_ir import AssuranceLevel, PredicateExpr

_MAX_RULE_SLICES = 129  # 64 RuleLayers can introduce at most 128 boundary points -> 129 disjoint sub-windows.


class RuleConflictWitness(Contract):
    """Formal zero-data MDD conflict proof between two active, non-overriding RuleLayers."""

    left_layer_id: Key
    right_layer_id: Key
    target_scope: Key = "population"
    overlap_window: Period | None = None
    proof_status: Literal["counterexample_proved", "mdd_unknown_fail_closed"] = "counterexample_proved"
    relation: Literal["different", "wider", "narrower", "unknown"]
    typed_witness: Json | None = None
    witness_description: str = Field(min_length=1, max_length=600)
    overlapping_domain_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def validate_witness(self) -> Self:
        if self.left_layer_id == self.right_layer_id:
            raise ValueError("规则冲突见证必须涉及两个不同的规则层。")
        if self.relation == "unknown" and self.proof_status != "mdd_unknown_fail_closed":
            raise ValueError("relation='unknown' 必须标记为 mdd_unknown_fail_closed。")
        if self.proof_status == "counterexample_proved":
            if self.relation == "unknown" or not self.typed_witness:
                raise ValueError("counterexample_proved 必须提供具体的 typed_witness 且 relation 不得为 unknown。")
        return self


class RuleWindowSlice(Contract):
    """One half-open effective sub-window `[period.start, period.end)` with resolved rule predicate."""

    period: Period
    active_layer_ids: list[Key] = Field(default_factory=list, max_length=64)
    overridden_layer_ids: list[Key] = Field(default_factory=list, max_length=64)
    effective_predicate: PredicateExpr | None = None

    @model_validator(mode="after")
    def validate_slice(self) -> Self:
        if len(set(self.active_layer_ids)) != len(self.active_layer_ids):
            raise ValueError("active_layer_ids 不得重复。")
        if len(set(self.overridden_layer_ids)) != len(self.overridden_layer_ids):
            raise ValueError("overridden_layer_ids 不得重复。")
        if set(self.active_layer_ids) & set(self.overridden_layer_ids):
            raise ValueError("同一规则层在同一时间窗内不能既生效又被完全覆盖。")
        if self.active_layer_ids and self.effective_predicate is None:
            raise ValueError("包含生效规则层的时间切片必须给出降阶后的 effective_predicate。")
        return self


class CompiledRuleSchedule(Contract):
    """Conflict-free, gap-free piecewise rule compilation per fact/day_term over a business period."""

    fact_id: Key
    day_term: Key
    target_scope: Key = "population"
    period: Period
    slices: list[RuleWindowSlice] = Field(min_length=1, max_length=_MAX_RULE_SLICES)
    lowered_mode: Literal["single_predicate", "piecewise_slices"] = Field(
        default="single_predicate", exclude_if=lambda v: v == "single_predicate"
    )
    lowered_predicate: PredicateExpr | None = None
    mdd_proof_digest: str = Field(min_length=16, max_length=128)
    conflicts: list[RuleConflictWitness] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def validate_exact_partition_and_lowering(self) -> Self:
        if self.conflicts:
            raise ValueError("存在未裁决的规则层冲突，不得产出可执行规则计划。")
        if self.slices[0].period.start != self.period.start or self.slices[-1].period.end != self.period.end:
            raise ValueError("编译后的规则时间切片必须精确覆盖整个请求期间。")
        for prev, curr in zip(self.slices, self.slices[1:]):
            if prev.period.end != curr.period.start:
                raise ValueError("规则时间切片之间存在空洞或重叠。")
        has_active = any(s.active_layer_ids for s in self.slices)
        if has_active:
            if self.lowered_mode == "single_predicate" and self.lowered_predicate is None:
                raise ValueError("存在生效规则层时必须产出 lowered_predicate。")
            if self.lowered_mode == "piecewise_slices":
                if self.lowered_predicate is not None:
                    raise ValueError("piecewise_slices 模式下 lowered_predicate 必须为空。")
                if len(self.slices) < 2:
                    raise ValueError("piecewise_slices 模式仅适用于至少 2 个时间切片的分段计划。")
        else:
            if (
                self.lowered_mode != "single_predicate"
                or len(self.slices) != 1
                or self.lowered_predicate is not None
                or self.slices[0].effective_predicate is not None
            ):
                raise ValueError("无生效规则层时必须为单一全期间恒等切片且 lowered_predicate 为 None。")
        return self


class TemporalJoinProof(Contract):
    """Per-fact, per-edge TSE proof verifying multiplicity, unmatched policy, overlap & source pins."""

    fact_id: Key
    edge_id: Key
    role: Key
    temporal_mode: Literal["static", "scd2_interval", "as_of"]
    temporal_anchor: Literal["fact_day", "period_end", "as_of_date"] = "fact_day"
    cardinality: Literal["1:1", "N:1"]
    unmatched_policy: Literal["allow_null", "reject", "unknown_member"] = "allow_null"
    to_source_id: Member
    to_table: Member
    to_source_pin: str = Field(min_length=1, max_length=128)
    to_snapshot_id: Member | None = None
    as_of_applied: datetime | None = None
    input_fact_rows: int = Field(ge=0)
    joined_rows: int = Field(ge=0)
    max_matches_per_fact: int = Field(default=1, ge=0)
    overlap_violations: int = Field(default=0, ge=0)
    unmatched_rows: int = Field(default=0, ge=0)
    statement_digests: list[str] = Field(min_length=1, max_length=8)
    proof_digest: str = Field(min_length=16, max_length=128)

    @model_validator(mode="after")
    def enforce_join_invariants(self) -> Self:
        if self.joined_rows != self.input_fact_rows:
            raise ValueError(
                f"实体关联 {self.edge_id} 导致事实行数变化（{self.input_fact_rows} -> {self.joined_rows}），存在扇出或丢行。"
            )
        if self.unmatched_rows > self.input_fact_rows:
            raise ValueError(
                f"未匹配行数（{self.unmatched_rows}）不得超过输入事实行数（{self.input_fact_rows}）。"
            )
        if self.unmatched_policy == "reject" and self.unmatched_rows > 0:
            raise ValueError(f"实体关联 {self.edge_id} 策略为 reject，但存在 {self.unmatched_rows} 行未匹配。")
        if self.max_matches_per_fact > 1:
            raise ValueError(f"实体关联 {self.edge_id} 单行最大匹配数 {self.max_matches_per_fact} > 1，违反 1:1 / N:1 基数。")
        if (self.input_fact_rows == 0 or self.unmatched_rows == self.input_fact_rows) and self.max_matches_per_fact != 0:
            raise ValueError("无任何匹配事实行时 max_matches_per_fact 必须为 0。")
        if self.overlap_violations > 0:
            raise ValueError(f"时态关联 {self.edge_id} 存在 {self.overlap_violations} 处有效区间或版本重叠冲突。")
        if (self.temporal_mode == "as_of" or self.temporal_anchor == "as_of_date") and self.as_of_applied is None:
            raise ValueError("as_of 关联或 as_of_date 锚点证明必须记录实际应用的 as_of_applied 时点。")
        if self.as_of_applied is not None and self.as_of_applied.utcoffset() is None:
            raise ValueError("as_of_applied 必须携带显式时区偏移。")
        if any(len(d.strip()) < 16 for d in self.statement_digests):
            raise ValueError("statement_digests 必须包含合法的非空 SQL 语句摘要。")
        return self


class FactAssuranceProof(Contract):
    """Per-fact integrity proof preventing cross-fact empty-day or zero-parent masking."""

    fact_id: Key
    achieved_level: AssuranceLevel
    raw_row_count: int = Field(ge=0)
    verified_empty_days: list[date] = Field(default_factory=list)
    missing_days: list[date] = Field(default_factory=list)
    missing_keys_count: int = Field(default=0, ge=0)
    extra_keys_count: int = Field(default=0, ge=0)
    duplicate_keys_count: int = Field(default=0, ge=0)
    control_digest: str | None = None
    source_pin: str = Field(min_length=1, max_length=128)
    statement_digests: list[str] = Field(min_length=1, max_length=16)
    join_proofs: list[TemporalJoinProof] = Field(default_factory=list, max_length=32)
    rule_schedule_digests: dict[Key, str] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def validate_fact_proof(self) -> Self:
        if set(self.verified_empty_days) & set(self.missing_days):
            raise ValueError(f"事实 {self.fact_id} 的同一业务日不得同时出现在 verified_empty_days 与 missing_days。")
        if self.achieved_level in ("L2", "L3") and not (self.control_digest and self.control_digest.strip()):
            raise ValueError(f"事实 {self.fact_id} 达成 {self.achieved_level} 时必须附带非空 control_digest。")
        if self.achieved_level == "L3" and (
            self.missing_keys_count > 0 or self.extra_keys_count > 0 or self.duplicate_keys_count > 0 or self.missing_days
        ):
            raise ValueError(f"事实 {self.fact_id} 存在缺键/多键/重键/缺日时不得签发 L3。")
        seen_edges: set[str] = set()
        for jp in self.join_proofs:
            if jp.fact_id != self.fact_id:
                raise ValueError(f"关联证明 {jp.edge_id} 的 fact_id {jp.fact_id} 与事实 {self.fact_id} 不一致。")
            if jp.edge_id in seen_edges:
                raise ValueError(f"事实 {self.fact_id} 存在重复的关联证明 {jp.edge_id}。")
            seen_edges.add(jp.edge_id)
        return self
