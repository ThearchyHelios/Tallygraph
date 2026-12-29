"""Contract 3: Slim Host, Normalized Relational Storage & Low-Friction Human Review (R1 Phase 0.2 hardened).

Fixes remaining R1 P0 findings:
- Resolves register/trial chicken-and-egg cycle cleanly:
  `ReviewPacket` -> `RegistrationCommandV2` (saves `RegistrationRecord(status="pending_trial")`)
  -> server executes & seals fresh post-registration trial (`sealed_trial_id`, `status="active"`)
  -> `can_submit=True` -> governance `model` & `binding` reviews -> `publish()`.
- `RegistrationRecord` strictly enforces consistency between `assurance_level`, `roster_binding`,
  `status`, and `sealed_trial_id` (active L3 row with L1 binding or missing sealed_trial_id is rejected!).
- `ObligationRecord` rejects blank/whitespace-only strings in `evidence_refs` for satisfied factual/derived claims.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import Field, StrictBool, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Period
from .tsm_ir import AssuranceLevel, PublishAssuranceLevel

ClaimKind = Literal["normative", "factual", "derived", "hypothetical"]
_ROSTER_MODE_TO_LEVEL = {
    "L3_roster_snapshot": "L3",
    "L2_batch_control": "L2",
    "L1_explore_only": "L1",
}
_ASSURANCE_RANK = {"L1": 1, "L2": 2, "L3": 3}


class ConsequenceContrast(Contract):
    """Concrete numerical & representative witness rows distinguishing candidate variants."""

    contrast_id: str = Field(min_length=4, max_length=64)
    summary: Label
    variant_values: dict[str, str] = Field(min_length=2, max_length=8)
    affected_row_count: int = Field(ge=0)
    sample_witnesses: list[Json] = Field(default_factory=list, max_length=10)


class ExceptionItem(Contract):
    """Only unmapped, conflicting, or high-risk document spans require human disposition."""

    item_id: str = Field(min_length=4, max_length=64)
    kind: Literal["conflict", "unmapped_constraint", "reextract_diff", "domain_anomaly"]
    source_span: str = Field(min_length=1, max_length=1000)
    summary: Label
    default_suggestion: Literal["apply", "exclude", "defer"] = "apply"


class ExceptionDisposition(Contract):
    item_id: str = Field(min_length=4, max_length=64)
    action: Literal["apply", "exclude", "defer"]
    note: str = Field(default="", max_length=300)


class RosterBinding(Contract):
    """References an authorized pinned roster snapshot or L2 batch control — ZERO 50k paste."""

    mode: Literal["L3_roster_snapshot", "L2_batch_control", "L1_explore_only"]
    source_id: Member | None = None
    table: Member | None = None
    snapshot_id: Member | None = None
    row_count: int = Field(default=0, ge=0)
    content_digest: str = Field(default="", max_length=128)
    allow_empty_days: StrictBool = True
    independent_attested: StrictBool = False

    @model_validator(mode="after")
    def valid_mode(self) -> Self:
        if self.mode == "L3_roster_snapshot":
            if not (self.source_id and self.table and self.snapshot_id and len(self.content_digest.strip()) >= 16):
                raise ValueError("L3 模式必须绑定独立清单数据源、表名、固定 snapshot_id 及服务端内容摘要。")
        elif self.mode == "L2_batch_control":
            if not self.source_id:
                raise ValueError("L2 批次控制模式必须绑定受管数据源。")
        return self


class ReviewPacket(Contract):
    """Server-issued low-friction review payload bound to exact study revision & evidence."""

    packet_id: str = Field(min_length=8, max_length=128)
    study_id: Member
    actor_id: Member
    head_revision: int = Field(ge=0)
    selected_variant_index: int = Field(ge=0)
    option_digest: str = Field(min_length=16, max_length=128)
    evidence_digest: str = Field(min_length=16, max_length=128)
    authority_digest: str = Field(min_length=16, max_length=128)
    period: Period
    rendered_definition: str = Field(min_length=1)
    rendered_population: str = Field(min_length=1)
    contrasts: list[ConsequenceContrast] = Field(default_factory=list, max_length=12)
    exceptions: list[ExceptionItem] = Field(default_factory=list, max_length=32)
    achieved_assurance: AssuranceLevel
    recommended_roster: RosterBinding | None = None


class RegistrationCommandV2(Contract):
    """Submits a pending owner registration decision bound to `ReviewPacket`.

    Lifecycle (resolves R1 P0 trial cycle):
    1. `register_v2(cmd)` validates exact `packet_id` & `exception_dispositions` coverage and
       persists `RegistrationRecord(status="pending_trial", sealed_trial_id=None)`.
    2. Server executes & seals a fresh post-registration trial on the exact registered period
       and transitions `RegistrationRecord` to `status="active"` with `sealed_trial_id`.
    3. Only `status="active"` with a matching `sealed_trial_id` grants `can_submit=True`.
    """

    study_id: Member
    packet_id: str = Field(min_length=8, max_length=128)
    expected_head_revision: int = Field(ge=0)
    option_digest: str = Field(min_length=16, max_length=128)
    preview_trial_id: Member | None = None
    variant_index: int = Field(ge=0)
    period: Period
    roster_binding: RosterBinding
    fact_controls: dict[Key, RosterBinding] = Field(
        default_factory=dict, max_length=24, exclude_if=lambda v: not v
    )
    assurance_level: PublishAssuranceLevel = "L2"
    exception_dispositions: list[ExceptionDisposition] = Field(default_factory=list, max_length=64)
    glossary_overrides: dict[Key, Label] = Field(default_factory=dict, max_length=128)
    confirm_semantics: StrictBool
    confirm_authority: StrictBool

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        if not (self.confirm_semantics and self.confirm_authority):
            raise ValueError("正式登记必须由本人显式确认业务语义与签认权限。")
        bound_level = _ROSTER_MODE_TO_LEVEL[self.roster_binding.mode]
        if bound_level != self.assurance_level:
            raise ValueError(
                f"登记信任级别 {self.assurance_level} 与所绑定的清单/控制模式 {self.roster_binding.mode} 不一致。"
            )
        if self.assurance_level == "L3" and not self.roster_binding.independent_attested:
            raise ValueError("L3 登记必须显式确认应报清单来源独立性。")
        for fid, ctrl in self.fact_controls.items():
            ctrl_level = _ROSTER_MODE_TO_LEVEL[ctrl.mode]
            if _ASSURANCE_RANK[ctrl_level] < _ASSURANCE_RANK[self.assurance_level]:
                raise ValueError(f"事实 {fid} 的控制模式 {ctrl.mode} 低于登记目标级别 {self.assurance_level}。")
            if ctrl_level == "L3" and not ctrl.independent_attested:
                raise ValueError(f"事实 {fid} 的 L3 清单必须显式确认来源独立性。")
        seen_ids: set[str] = set()
        for disp in self.exception_dispositions:
            if disp.item_id in seen_ids:
                raise ValueError(f"异常项 {disp.item_id} 存在重复或矛盾处置。")
            seen_ids.add(disp.item_id)
        return self


class SemanticProjectionDigest(Contract):
    """Single shared Phase 2 semantic projection hashed across registration, trials, blind compare & authority."""

    proposal_digest: str = Field(min_length=16, max_length=128)
    facts_digest: str = Field(min_length=16, max_length=128)
    relations_digest: str = Field(min_length=16, max_length=128)
    rule_layers_digest: str = Field(min_length=16, max_length=128)
    controls_digest: str = Field(min_length=16, max_length=128)
    combined_digest: str = Field(min_length=16, max_length=128)


class ScopedAuthorityDigest(Contract):
    """Hashes ONLY actor grant generation + specifically bound source snapshots (never ambient AuditEvents)."""

    actor_id: Member
    role: Literal["admin", "builder", "user"]
    grant_generation: int = Field(ge=0)
    bound_sources: dict[Member, str] = Field(default_factory=dict)
    digest: str = Field(min_length=16, max_length=128)


class LearningEventRecord(Contract):
    """Relational row contract for `tally_learning_events` (unique `(study_id, revision)` + atomic CAS)."""

    event_id: Member
    study_id: Member
    revision: int = Field(ge=0)
    action_id: Member | None = None
    kind: Literal["begin", "propose", "answer", "trial", "register", "withdraw", "restore", "defer", "reextract"]
    actor_id: Member
    parent_digest: str = Field(default="", max_length=128)
    payload_digest: str = Field(min_length=16, max_length=128)
    delta: Json = Field(default_factory=dict)
    created_at: datetime | None = None


class RegistrationRecord(Contract):
    """Relational row contract for `tally_registrations` enforcing lifecycle & binding consistency."""

    registration_id: Member
    study_id: Member
    revision: int = Field(ge=0)
    action_id: Member
    sealed_trial_id: Member | None = None
    status: Literal["pending_trial", "active", "withdrawn", "deferred", "superseded"] = "pending_trial"
    actor_id: Member
    assurance_level: PublishAssuranceLevel
    authority_digest: str = Field(min_length=16, max_length=128)
    definition_digest: str = Field(min_length=16, max_length=128)
    roster_binding: RosterBinding
    fact_controls: dict[Key, RosterBinding] = Field(
        default_factory=dict, max_length=24, exclude_if=lambda v: not v
    )
    period: Period
    re_review_required: StrictBool = False
    created_at: datetime | None = None

    @model_validator(mode="after")
    def validate_record_consistency(self) -> Self:
        bound_level = _ROSTER_MODE_TO_LEVEL[self.roster_binding.mode]
        if bound_level != self.assurance_level:
            raise ValueError("登记记录的 assurance_level 与 roster_binding.mode 不一致。")
        if self.assurance_level == "L3" and not self.roster_binding.independent_attested:
            raise ValueError("L3 登记记录必须保留 independent_attested=True。")
        for fid, ctrl in self.fact_controls.items():
            ctrl_level = _ROSTER_MODE_TO_LEVEL[ctrl.mode]
            if _ASSURANCE_RANK[ctrl_level] < _ASSURANCE_RANK[self.assurance_level]:
                raise ValueError(f"登记记录的事实 {fid} 控制模式 {ctrl.mode} 低于 {self.assurance_level}。")
            if ctrl_level == "L3" and not ctrl.independent_attested:
                raise ValueError(f"登记记录的事实 {fid} L3 清单必须保留 independent_attested=True。")
        if self.status == "active" and not self.sealed_trial_id:
            raise ValueError("active 状态的登记记录必须绑定登记后封存试算 sealed_trial_id。")
        return self


class ObligationRecord(Contract):
    """Relational row contract for `tally_obligations` enforcing D3 claim distinction."""

    obligation_id: Member
    study_id: Member
    revision: int = Field(ge=0)
    registration_id: Member | None = None
    claim_kind: ClaimKind
    control_key: str = Field(min_length=1, max_length=128)
    status: Literal["satisfied", "pending", "violated", "unknown"]
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)
    detail: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def enforce_d3_evidence(self) -> Self:
        if any(not ref.strip() for ref in self.evidence_refs):
            raise ValueError("evidence_refs 不允许包含空白字符串。")
        if self.status == "satisfied" and self.claim_kind in ("factual", "derived") and not self.evidence_refs:
            raise ValueError(f"D3 约束：{self.claim_kind} 类主张标为 satisfied 时必须附带非空证据引用。")
        return self


class DependencyEdgeRecord(Contract):
    """Relational reverse-dependency edge for G4 invalidation & belief revision."""

    edge_id: Member
    upstream_kind: Literal["source", "snapshot", "release", "registration", "obligation", "claim"]
    upstream_id: Member
    downstream_kind: Literal["release", "registration", "obligation", "record", "watch", "investigation"]
    downstream_id: Member
    relation: Literal["reads", "derives_from", "attests", "invalidates"] = "derives_from"
