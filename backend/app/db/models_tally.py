"""TallyGraph persistence. Released definitions and sealed records are append-only.

Separate event / action / material tables keep mutable operational state outside
the immutable records. No foreign key with a cascading delete to a live source.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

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
