"""Contract 3: Slim Host, Normalized Relational Storage & Low-Friction Human Review.

Eliminates:
- O(R^2) full-state JSON snapshot chains inside `TallyStudy.state`.
- `SELECT User FOR UPDATE` on read endpoints (`GET /learning/{uid}`).
- Inline 50,000-row manual/tab-pasted `Registration.members` payloads.
- 60-checkbox raw-JSON forms and per-line manual prose justification rituals.
- Ambient `AuditEvent` / unrelated-table snapshot invalidation of in-flight approvals.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import Field, model_validator

from ..contracts import Contract, Json, Key, Label, Member, Period
from .tsm_ir import AssuranceLevel

ClaimKind = Literal["normative", "factual", "derived", "hypothetical"]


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
    """References an authorized roster table/snapshot — ZERO inline 50k row copy-paste."""

    mode: Literal["L3_roster_snapshot", "L2_batch_control", "L1_explore_only"]
    source_id: Member | None = None
    table: Member | None = None
    snapshot_id: Member | None = None
    row_count: int = Field(default=0, ge=0)
    content_digest: str = Field(default="", max_length=128)
    allow_empty_days: bool = True
    independent_attested: bool = False

    @model_validator(mode="after")
    def valid_mode(self) -> Self:
        if self.mode == "L3_roster_snapshot" and (not self.source_id or not self.table):
            raise ValueError("L3 模式必须绑定独立清单数据源与表名。")
        return self


class ReviewPacket(Contract):
    """Low-friction review payload replacing 60-checkbox raw JSON & 50k-row paste forms."""

    study_id: Member
    revision: int = Field(ge=0)
    selected_variant_index: int = Field(ge=0)
    rendered_definition: str
    rendered_population: str
    contrasts: list[ConsequenceContrast] = Field(default_factory=list, max_length=12)
    exceptions: list[ExceptionItem] = Field(default_factory=list, max_length=32)
    achieved_assurance: AssuranceLevel
    recommended_roster: RosterBinding | None = None


class RegistrationCommandV2(Contract):
    """Concise, consequence- & exception-driven owner registration command."""

    study_id: Member
    revision: int = Field(ge=0)
    variant_index: int = Field(ge=0)
    period: Period
    roster_binding: RosterBinding
    assurance_level: AssuranceLevel = "L2"
    exception_dispositions: list[ExceptionDisposition] = Field(default_factory=list, max_length=64)
    glossary_overrides: dict[Key, Label] = Field(default_factory=dict, max_length=128)
    confirm_semantics: bool = True
    confirm_authority: bool = True


class ScopedAuthorityDigest(Contract):
    """Hashes ONLY actor grant + bound fact/roster snapshots (never ambient AuditEvents)."""

    actor_id: Member
    role: Literal["admin", "builder", "user"]
    bound_sources: dict[Member, str] = Field(default_factory=dict)
    digest: str = Field(min_length=16, max_length=128)


class LearningEventRecord(Contract):
    """Relational row contract for `tally_learning_events` (replaces state JSON chain)."""

    event_id: Member
    study_id: Member
    revision: int = Field(ge=0)
    kind: Literal["begin", "propose", "answer", "trial", "register", "withdraw", "restore", "reextract"]
    actor_id: Member
    parent_digest: str = Field(default="", max_length=128)
    payload_digest: str = Field(min_length=16, max_length=128)
    delta: Json = Field(default_factory=dict)
    created_at: datetime | None = None


class RegistrationRecord(Contract):
    """Relational row contract for `tally_registrations`."""

    registration_id: Member
    study_id: Member
    revision: int = Field(ge=0)
    status: Literal["active", "withdrawn", "superseded"] = "active"
    actor_id: Member
    assurance_level: AssuranceLevel
    authority_digest: str = Field(min_length=16, max_length=128)
    definition_digest: str = Field(min_length=16, max_length=128)
    roster_binding: RosterBinding
    period: Period
    created_at: datetime | None = None


class ObligationRecord(Contract):
    """Relational row contract for `tally_obligations` enforcing D3 claim distinction."""

    obligation_id: Member
    study_id: Member
    registration_id: Member | None = None
    claim_kind: ClaimKind
    control_key: str = Field(min_length=1, max_length=128)
    status: Literal["satisfied", "pending", "violated", "unknown"]
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)
    detail: str = Field(default="", max_length=500)


class DependencyEdgeRecord(Contract):
    """Relational reverse-dependency edge for G4 invalidation & belief revision."""

    edge_id: Member
    upstream_kind: Literal["source", "snapshot", "release", "registration", "claim"]
    upstream_id: Member
    downstream_kind: Literal["release", "record", "watch", "investigation"]
    downstream_id: Member
    relation: Literal["reads", "derives_from", "attests", "invalidates"] = "derives_from"
