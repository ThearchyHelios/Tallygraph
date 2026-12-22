"""Append-only review, publication and retirement snapshots, isolated from current facts."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, new_id, utcnow


class CaseRevision(Base):
    __tablename__ = "monitoring_case_revisions"
    __table_args__ = (
        UniqueConstraint("case_id", "revision"),
        UniqueConstraint("request_key"),
        Index("ix_case_methods", "boundary", "compatibility", "state", "valid_until"),
        Index("ix_case_dependencies", "incident_id", "review_ref"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    case_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    incident_id: Mapped[str] = mapped_column(String(32))
    review_ref: Mapped[str] = mapped_column(String(32))
    boundary: Mapped[str] = mapped_column(String(64))
    compatibility: Mapped[str] = mapped_column(String(64))
    source: Mapped[dict[str, Any]]
    content: Mapped[dict[str, Any]]
    actor: Mapped[str] = mapped_column(String(120))
    actor_ref: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(24))
    decision: Mapped[str] = mapped_column(String(600), default="")
    valid_until: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Receipts never cache a visible response. A retry must still pass today's authorization.
    request_key: Mapped[str] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64))


class CaseFeedback(Base):
    """A use of one approved revision in a different, independently authorized investigation."""

    __tablename__ = "monitoring_case_feedback"
    __table_args__ = (
        UniqueConstraint("case_id", "revision", "run_id", "actor_ref"),
        UniqueConstraint("request_key"),
        Index("ix_case_feedback_method", "signature", "rating"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    case_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[str] = mapped_column(String(32))
    actor_ref: Mapped[str] = mapped_column(String(128))
    signature: Mapped[str] = mapped_column(String(64))
    rating: Mapped[str] = mapped_column(String(24))
    decision: Mapped[str] = mapped_column(String(600))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    request_key: Mapped[str] = mapped_column(String(64))
    request_digest: Mapped[str] = mapped_column(String(64))
