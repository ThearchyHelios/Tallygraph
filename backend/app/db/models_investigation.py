"""Durable investigation state and independently metered, fenced tool calls."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, new_id, utcnow


class Investigation(Base):
    __tablename__ = "monitoring_investigations"
    __table_args__ = (
        Index("ix_investigation_lease", "state", "expires"),
        Index("ix_investigation_actor", "run_id", "actor_ref", "created_at"),
        UniqueConstraint("request_key"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(String(32))
    actor_ref: Mapped[str] = mapped_column(String(128))
    context: Mapped[dict[str, Any]]
    request_key: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    mode: Mapped[str] = mapped_column(String(24), default="deterministic")
    state: Mapped[str] = mapped_column(String(16), default="queued")
    stop_reason: Mapped[str] = mapped_column(String(48), default="")
    token: Mapped[str | None] = mapped_column(String(32))
    expires: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    deadline: Mapped[datetime] = mapped_column(UTCDateTime())
    limits: Mapped[dict[str, Any]]
    queries: Mapped[int] = mapped_column(Integer, default=0)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    tools: Mapped[int] = mapped_column(Integer, default=0)
    actions: Mapped[dict[str, Any]] = mapped_column(default=dict)


class Reservation(Base):
    __tablename__ = "monitoring_budget_reservations"
    __table_args__ = (
        UniqueConstraint("investigation_id", "operation"),
        Index("ix_investigation_meter", "investigation_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    investigation_id: Mapped[str] = mapped_column(String(32))
    token: Mapped[str] = mapped_column(String(32))
    operation: Mapped[str] = mapped_column(String(64))
    stage: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16), default="reserved")
    source_cap: Mapped[int]
    sources: Mapped[int] = mapped_column(default=0)
    models: Mapped[int]
    depth: Mapped[int]
    hops: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    finished: Mapped[datetime | None] = mapped_column(UTCDateTime())


class InvestigationStep(Base):
    __tablename__ = "monitoring_investigation_steps"
    __table_args__ = (UniqueConstraint("investigation_id", "ordinal"), UniqueConstraint("reservation_id"))
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    investigation_id: Mapped[str] = mapped_column(String(32), index=True)
    reservation_id: Mapped[str] = mapped_column(String(32))
    ordinal: Mapped[int]
    tool: Mapped[str] = mapped_column(String(32))
    output: Mapped[dict[str, Any]]
    sealed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class InvestigationSlot(Base):
    """One active investigation for an actor, security boundary and source revision."""
    __tablename__ = "monitoring_investigation_slots"
    slot: Mapped[str] = mapped_column(String(64), primary_key=True)
    investigation_id: Mapped[str] = mapped_column(String(32), unique=True)
