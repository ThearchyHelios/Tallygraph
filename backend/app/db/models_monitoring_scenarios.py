"""Append-only policy and worksheet revisions. Numeric inputs stay behind source authorization."""
from datetime import datetime
from typing import Any

from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, new_id, utcnow


class ScenarioRevision(Base):
    __tablename__ = "monitoring_scenario_revisions"
    __table_args__ = (
        UniqueConstraint("run_id", "kind", "revision"),
        Index("ix_scenario_parent", "run_id", "control_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(24))
    revision: Mapped[int]
    control_id: Mapped[str | None] = mapped_column(String(32))
    basis: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(120))
    actor_ref: Mapped[str] = mapped_column(String(128))
    body: Mapped[dict[str, Any]]
    valid_until: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    request_digest: Mapped[str] = mapped_column(String(64))


class ScenarioDecision(Base):
    """One decision per immutable sheet. Approval changes a receipt, never a business schedule."""
    __tablename__ = "monitoring_scenario_decisions"
    __table_args__ = (Index("ix_monitoring_approval_sources", "run_id", "state"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    scenario_id: Mapped[str] = mapped_column(String(32), unique=True)
    run_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    state: Mapped[str] = mapped_column(String(32))
    choice: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(String(500))
    actor: Mapped[str] = mapped_column(String(120))
    actor_ref: Mapped[str] = mapped_column(String(128))
    seal: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    request_key: Mapped[str] = mapped_column(String(64), unique=True)
    request_digest: Mapped[str] = mapped_column(String(64))
    approval_task_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reviewed_by: Mapped[str | None] = mapped_column(String(120))
    review_note: Mapped[str | None] = mapped_column(String(500))
    review_key: Mapped[str | None] = mapped_column(String(64))
    review_digest: Mapped[str | None] = mapped_column(String(64))
