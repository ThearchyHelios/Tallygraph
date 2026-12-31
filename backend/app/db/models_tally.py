"""TallyGraph persistence. Released definitions and sealed records are append-only.

Separate event / action / material tables keep mutable operational state outside
the immutable records. No foreign key with a cascading delete to a live source.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column, synonym

from app.db.base import Base, TimestampMixin, UTCDateTime, _COLUMN_MIGRATIONS, new_id, utcnow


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


class TallyAmendmentProposal(Base, TimestampMixin):
    """The proposal in the investigation stays immutable. Only its review moves."""
    __tablename__ = "tally_amendment_proposals"
    __table_args__ = (
        CheckConstraint("(status = 'draft_proposal' AND linked_study_id IS NULL) OR "
                        "(status = 'submitted_to_study' AND linked_study_id IS NOT NULL)"),
    )

    proposal_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record_id: Mapped[str] = mapped_column(String(32), index=True)
    actor_id: Mapped[str] = mapped_column(String(128), index=True)
    source_release_id: Mapped[str] = mapped_column(String(32), index=True)
    pause_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="draft_proposal")
    linked_study_id: Mapped[str | None] = mapped_column(String(32), index=True)
    draft: Mapped[dict[str, Any]]
    pause: Mapped[dict[str, Any]]


class TallyMechanismTemplate(Base, Immutable):
    __tablename__ = "tally_mechanism_templates"

    template_id: Mapped[str] = mapped_column(String(96), unique=True)
    body: Mapped[dict[str, Any]]
    fingerprint: Mapped[str] = mapped_column(String(64))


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


# Existing Phase 1 rows have one roster_binding and no per-fact overrides.
_COLUMN_MIGRATIONS.append(("tally_registrations", "fact_controls", "JSON DEFAULT '{}'"))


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
    fact_controls: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default="{}")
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
                       period=row.period, roster_binding=row.roster_binding, fact_controls=row.fact_controls or {},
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


class TallyGrantGeneration(Base):
    """Revocation epoch. Keep the counter even if an identity is deleted and recreated."""
    __tablename__ = "tally_grant_generations"

    actor_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    generation: Mapped[int]


@event.listens_for(Base.metadata, "after_create")
def _grant_and_proof_guards(metadata, connection, tables, **kw):
    """Guard Core/bulk writes too. Install after the identity and Tally tables exist."""
    dialect = connection.dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        return
    created = {t.name for t in tables}
    sql = connection.exec_driver_sql
    sqlite = dialect == "sqlite"

    def install(name, table, timing, action, condition, body):
        if sqlite:
            sql(f"CREATE TRIGGER IF NOT EXISTS {name} {timing} {action} ON {table} "
                f"FOR EACH ROW WHEN {condition} BEGIN {body} END")
        else:
            sql(f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN {body} RETURN {'OLD' if action == 'DELETE' else 'NEW'}; END; $$")
            sql(f"DROP TRIGGER IF EXISTS {name} ON {table}")
            sql(f"CREATE TRIGGER {name} {timing} {action} ON {table} FOR EACH ROW "
                f"WHEN ({condition}) EXECUTE FUNCTION {name}()")

    if "tally_grant_generations" in created:
        def bump(actor):
            return (f"INSERT INTO tally_grant_generations (actor_id, generation) VALUES ({actor}, 1) "
                    "ON CONFLICT (actor_id) DO UPDATE SET generation = tally_grant_generations.generation + 1;")

        install("tally_user_grant", "users", "AFTER", "UPDATE",
                "OLD.role <> NEW.role OR OLD.disabled <> NEW.disabled OR OLD.kind <> NEW.kind",
                bump("NEW.id"))
        install("tally_user_removed", "users", "AFTER", "DELETE", "TRUE", bump("OLD.id"))
        install("tally_group_join", "group_members", "AFTER", "INSERT", "TRUE", bump("NEW.user_id"))
        install("tally_group_leave", "group_members", "AFTER", "DELETE", "TRUE", bump("OLD.user_id"))
        install("tally_group_move", "group_members", "AFTER", "UPDATE",
                "OLD.user_id <> NEW.user_id OR OLD.group_id <> NEW.group_id", bump("OLD.user_id"))
        install("tally_group_transfer", "group_members", "AFTER", "UPDATE",
                "OLD.user_id <> NEW.user_id", bump("NEW.user_id"))

    # An upgrade from the first normalized schema creates only the epoch
    # table. Install the proof guard on its pre-existing obligations too.
    if "tally_obligations" in created or "tally_grant_generations" in created:
        # JSON array length alone cannot reject ["   "], mixed blanks or JSON nulls.
        # Use the same Unicode whitespace set as str.strip() on both backends.
        spaces = [*range(9, 14), *range(28, 33), 133, 160, 5760, *range(8192, 8203), 8232, 8233,
                  8239, 8287, 12288]
        if sqlite:
            trim = "char(" + ",".join(map(str, spaces)) + ")"
            guard = ("SELECT RAISE(ABORT, 'invalid tally evidence') WHERE json_type(NEW.evidence_refs) <> 'array' "
                     "OR EXISTS (SELECT 1 FROM json_each(NEW.evidence_refs) "
                     f"WHERE type <> 'text' OR length(trim(value, {trim})) = 0);")
        else:
            trim = " || ".join(f"chr({code})" for code in spaces)
            guard = ("IF json_typeof(NEW.evidence_refs) <> 'array' OR EXISTS ("
                     "SELECT 1 FROM json_array_elements(NEW.evidence_refs) AS refs(val) "
                     f"WHERE json_typeof(val) <> 'string' OR btrim(val #>> '{{}}', {trim}) = '') THEN "
                     "RAISE EXCEPTION 'invalid tally evidence' USING ERRCODE = '23514'; END IF;")
        for action in ("INSERT", "UPDATE"):
            install("tally_proof_" + action.lower(), "tally_obligations", "BEFORE", action,
                    "NEW.status = 'satisfied' AND NEW.claim_kind IN ('factual', 'derived')", guard)


# Register Phase 5 additive platform tables on Base.metadata without altering Phase 1-4 tables.
from app.db.models_tally_v5 import (  # noqa: E402, F401
    TallyAuditEvent,
    TallyBlindReceipt,
    TallyCutoverRoute,
    TallyExchangeRecord,
    TallyPlatformJob,
    TallyTenantPolicy,
)

# Register outer-layer Batch Multi-Metric x Cross-DB Modeling tables on Base.metadata.
from app.db.models_tally_batch import (  # noqa: E402, F401
    TallyModelingBatch,
    TallyModelingBatchItem,
)
