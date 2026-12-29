"""TallyGraph persistence. Released definitions and sealed records are append-only.

Separate event / action / material tables keep mutable operational state outside
the immutable records. No foreign key with a cascading delete to a live source.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column, synonym

from app.db.base import Base, TimestampMixin, UTCDateTime, new_id, utcnow


class Immutable:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(128))
    actor_id: Mapped[str] = mapped_column(String(128))
    verified: Mapped[bool] = mapped_column(default=False)


class TallyDraft(Base, Immutable):
    __tablename__ = "tally_drafts"

    family: Mapped[str] = mapped_column(String(64), index=True)
    previous_id: Mapped[str | None] = mapped_column(String(32))
    model_revision: Mapped[str] = mapped_column(String(32))
    binding_revision: Mapped[str] = mapped_column(String(32))
    definition: Mapped[dict[str, Any]]
    fingerprint: Mapped[str] = mapped_column(String(64))
    impact: Mapped[dict[str, Any]]


class TallyRelease(Base, Immutable):
    __tablename__ = "tally_releases"
    __table_args__ = (Index("uq_tally_release_version", "family", "version", unique=True),)

    family: Mapped[str] = mapped_column(String(64), index=True)
    space_id: Mapped[str] = mapped_column(String(96), index=True)
    object_id: Mapped[str] = mapped_column(String(96), index=True)
    binding_key: Mapped[str] = mapped_column(String(96))
    version: Mapped[int]
    draft_id: Mapped[str] = mapped_column(String(32))
    manifest: Mapped[dict[str, Any]]
    fingerprint: Mapped[str] = mapped_column(String(64))


class TallyHead(Base, TimestampMixin):
    __tablename__ = "tally_heads"

    family: Mapped[str] = mapped_column(String(64), primary_key=True)
    release_id: Mapped[str] = mapped_column(String(32), index=True)
    generation: Mapped[int] = mapped_column(default=1)
    paused: Mapped[bool] = mapped_column(default=False)
    disabled: Mapped[list[Any]] = mapped_column(default=list)


class TallyEvent(Base, Immutable):
    __tablename__ = "tally_events"

    subject_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)


class TallyAction(Base, TimestampMixin):
    __tablename__ = "tally_actions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    dedupe: Mapped[str] = mapped_column(String(64), unique=True)
    intent: Mapped[str] = mapped_column(String(64))
    release_id: Mapped[str] = mapped_column(String(32), index=True)
    actor_id: Mapped[str] = mapped_column(String(128), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    purpose: Mapped[str] = mapped_column(String(24))
    state: Mapped[str] = mapped_column(String(24), index=True)
    attempt: Mapped[int] = mapped_column(default=1)
    lease: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    reserved: Mapped[dict[str, Any]] = mapped_column(default=dict)
    consumed: Mapped[dict[str, Any]] = mapped_column(default=dict)
    failure: Mapped[dict[str, Any]] = mapped_column(default=dict)
    result_id: Mapped[str | None] = mapped_column(String(32))


class TallyRecord(Base, Immutable):
    """Observation, analysis, investigation, rule comparison, report or correction."""
    __tablename__ = "tally_records"

    release_id: Mapped[str] = mapped_column(String(32), index=True)
    action_id: Mapped[str] = mapped_column(String(32), index=True)
    run_id: Mapped[str | None] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)
    purpose: Mapped[str] = mapped_column(String(24))
    parents: Mapped[list[Any]] = mapped_column(default=list)
    body: Mapped[dict[str, Any]]
    fingerprint: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class TallyMaterial(Base):
    """Private evidence. Deliberately outside generic artifact-by-content authorization."""
    __tablename__ = "tally_material"

    record_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    content: Mapped[dict[str, Any]]
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class TallyPin(Base):
    __tablename__ = "tally_pins"

    action_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class TallyDelivery(Base, Immutable):
    __tablename__ = "tally_deliveries"

    dedupe: Mapped[str] = mapped_column(String(64), unique=True)
    record_id: Mapped[str] = mapped_column(String(32), index=True)
    recipient: Mapped[str] = mapped_column(String(128), index=True)
    replaces: Mapped[str | None] = mapped_column(String(32))
    channel: Mapped[str] = mapped_column(String(24), default="inbox")
    projection: Mapped[dict[str, Any]]


class TallyWatch(Base, TimestampMixin):
    __tablename__ = "tally_watches"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    release_id: Mapped[str] = mapped_column(String(32), index=True)
    owner: Mapped[str] = mapped_column(String(128), index=True)
    spec: Mapped[dict[str, Any]]
    revision: Mapped[int] = mapped_column(default=1)
    status: Mapped[str] = mapped_column(String(24), index=True)
    next_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    last_result: Mapped[dict[str, Any]] = mapped_column(default=dict)


class TallyWindow(Base, TimestampMixin):
    """One monitor owns a business window. Retries and acknowledgements have separate events."""
    __tablename__ = "tally_windows"
    __table_args__ = (Index("uq_tally_window_position", "watch_id", "position", unique=True),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    watch_id: Mapped[str] = mapped_column(String(32), index=True)
    position: Mapped[int]
    revision: Mapped[int]
    period: Mapped[dict[str, Any]]
    request: Mapped[dict[str, Any]]
    plan_id: Mapped[str] = mapped_column(String(64))
    action_key: Mapped[str] = mapped_column(String(128))
    attempt: Mapped[int] = mapped_column(default=1)
    lease: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    state: Mapped[str] = mapped_column(String(24), index=True)
    record_id: Mapped[str | None] = mapped_column(String(32), index=True)
    decision: Mapped[dict[str, Any]] = mapped_column(default=dict)
    handling: Mapped[str] = mapped_column(String(24), default="none")


class TallyStudy(Base, TimestampMixin):
    """Unpublished, versioned learning tasks. Never a production lookup source."""
    __tablename__ = "tally_studies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(String(128), index=True)
    revision: Mapped[int] = mapped_column(default=0)
    state: Mapped[dict[str, Any]]


class TallyLearningAction(Base, TimestampMixin):
    """One durable reservation per learning intent, separate from released result actions."""
    __tablename__ = "tally_learning_actions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(String(128), index=True)
    study_id: Mapped[str] = mapped_column(String(32), index=True)
    revision: Mapped[int]
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    # Unique while running and after success. Failed attempts keep their own meter.
    slot: Mapped[str | None] = mapped_column(String(64), unique=True)
    intent: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(24))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    usage: Mapped[dict[str, Any]]
    evidence: Mapped[dict[str, Any]] = mapped_column(default=dict)


class TallyLearningEvent(Base):
    """One authenticated transition per head. Operational evidence stays on its action."""
    __tablename__ = "tally_learning_events"
    __table_args__ = (
        UniqueConstraint("study_id", "revision"),
        UniqueConstraint("action_id"),
        CheckConstraint("revision >= 1 AND length(CAST(delta AS TEXT)) <= 32768"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    event_id = synonym("id")
    study_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    action_id: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(20))
    parent_digest: Mapped[str] = mapped_column(String(64))
    payload_digest: Mapped[str] = mapped_column(String(64))
    delta: Mapped[dict[str, Any]]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TallyRegistration(Base):
    __tablename__ = "tally_registrations"
    __table_args__ = (
        UniqueConstraint("study_id", "revision"),
        CheckConstraint("status IN ('pending_trial','active','withdrawn','deferred','superseded')"),
        CheckConstraint("assurance_level IN ('L2','L3')"),
        CheckConstraint("status <> 'active' OR (sealed_trial_id IS NOT NULL AND NOT re_review_required)"),
        CheckConstraint("status <> 'pending_trial' OR sealed_trial_id IS NULL"),
        CheckConstraint("sealed_trial_id IS NULL OR sealed_trial_id <> action_id"),
        CheckConstraint("length(CAST(roster_binding AS TEXT)) <= 8192"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    registration_id = synonym("id")
    study_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    action_id: Mapped[str] = mapped_column(ForeignKey("tally_learning_actions.id"), unique=True)
    sealed_trial_id: Mapped[str | None] = mapped_column(ForeignKey("tally_learning_actions.id"), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="pending_trial")
    actor_id: Mapped[str] = mapped_column(String(128))
    assurance_level: Mapped[str] = mapped_column(String(2))
    authority_digest: Mapped[str] = mapped_column(String(64))
    definition_digest: Mapped[str] = mapped_column(String(64))
    roster_binding: Mapped[dict[str, Any]]
    period: Mapped[dict[str, Any]]
    re_review_required: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


@event.listens_for(TallyRegistration, "before_insert")
@event.listens_for(TallyRegistration, "before_update")
def _validate_registration(mapper, connection, row):
    from app.tally.v2_contracts.host_storage import RegistrationRecord
    RegistrationRecord(registration_id=row.id or new_id(), study_id=row.study_id, revision=row.revision,
                       actor_id=row.actor_id, action_id=row.action_id, sealed_trial_id=row.sealed_trial_id,
                       status=row.status or "pending_trial", assurance_level=row.assurance_level,
                       authority_digest=row.authority_digest, definition_digest=row.definition_digest,
                       period=row.period, roster_binding=row.roster_binding,
                       re_review_required=row.re_review_required or False)


class TallyObligation(Base):
    __tablename__ = "tally_obligations"
    __table_args__ = (
        CheckConstraint("claim_kind IN ('normative','factual','derived','hypothetical')"),
        CheckConstraint("status IN ('satisfied','pending','violated','unknown')"),
        CheckConstraint("json_array_length(evidence_refs) BETWEEN 0 AND 32 AND "
                        "(status <> 'satisfied' OR claim_kind NOT IN ('factual','derived') "
                        "OR json_array_length(evidence_refs) > 0)"),
        UniqueConstraint("registration_id", "control_key"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=new_id)
    obligation_id = synonym("id")
    study_id: Mapped[str] = mapped_column(String(32), index=True)
    revision: Mapped[int]
    registration_id: Mapped[str | None] = mapped_column(ForeignKey("tally_registrations.id"))
    claim_kind: Mapped[str] = mapped_column(String(16))
    control_key: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    evidence_refs: Mapped[list[Any]] = mapped_column(default=list)
    detail: Mapped[str] = mapped_column(String(500), default="")


@event.listens_for(TallyObligation, "before_insert")
@event.listens_for(TallyObligation, "before_update")
def _validate_evidence(mapper, connection, row):
    # Reject blank entries as well as absent proof, including on status changes.
    from app.tally.v2_contracts.host_storage import ObligationRecord
    ObligationRecord(obligation_id=row.id or new_id(), study_id=row.study_id, revision=row.revision,
                     registration_id=row.registration_id, claim_kind=row.claim_kind,
                     control_key=row.control_key, status=row.status, evidence_refs=row.evidence_refs or [],
                     detail=row.detail or "")


class TallyDependencyEdge(Base):
    __tablename__ = "tally_dependency_edges"
    __table_args__ = (
        UniqueConstraint("upstream_kind", "upstream_id", "downstream_kind", "downstream_id", "relation"),
        Index("ix_tally_dependency_target", "downstream_kind", "downstream_id"),
        CheckConstraint("upstream_kind IN ('source','snapshot','release','registration','obligation','claim')"),
        CheckConstraint("downstream_kind IN ('release','registration','obligation','record','watch','investigation')"),
        CheckConstraint("relation IN ('reads','derives_from','attests','invalidates')"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    edge_id = synonym("id")
    upstream_kind: Mapped[str] = mapped_column(String(24))
    upstream_id: Mapped[str] = mapped_column(String(256))
    downstream_kind: Mapped[str] = mapped_column(String(24))
    downstream_id: Mapped[str] = mapped_column(String(256))
    relation: Mapped[str] = mapped_column(String(24), default="derives_from")
