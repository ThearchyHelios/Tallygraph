"""Plan revisions are independent of both the metric version and its watches."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UTCDateTime, new_id, utcnow


class AttributionPlan(Base, TimestampMixin):
    __tablename__ = "attribution_plans"
    id: Mapped[str] = mapped_column(primary_key=True, default=new_id)
    owner: Mapped[str] = mapped_column(index=True)
    metric_key: Mapped[str] = mapped_column(index=True)
    metric_id: Mapped[str]
    access: Mapped[dict[str, Any]]
    draft: Mapped[dict[str, Any]]
    revision: Mapped[int] = mapped_column(default=1)
    active_version: Mapped[int | None]


class PlanRevision(Base):
    __tablename__ = "attribution_plan_revisions"
    plan_id: Mapped[str] = mapped_column(ForeignKey("attribution_plans.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    draft: Mapped[dict[str, Any]]
    action: Mapped[str]
    actor: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PlanVersion(Base):
    __tablename__ = "attribution_plan_versions"
    plan_id: Mapped[str] = mapped_column(ForeignKey("attribution_plans.id"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    draft: Mapped[dict[str, Any]]
    bindings: Mapped[dict[str, Any]]
    trial_id: Mapped[str]
    reason: Mapped[str]
    actor: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PlanRun(Base):
    __tablename__ = "attribution_plan_runs"
    __table_args__ = (
        UniqueConstraint("plan_id", "diagnosis_run_id"),
        Index("ix_plan_run_history", "plan_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(ForeignKey("attribution_plans.id"))
    version: Mapped[int | None]
    draft: Mapped[dict[str, Any]]
    draft_hash: Mapped[str]
    bindings: Mapped[dict[str, Any]]
    scope: Mapped[dict[str, Any]]
    status: Mapped[str]
    pairs: Mapped[list[Any]]
    watch_id: Mapped[str] = mapped_column(default="")
    watch_version: Mapped[int | None]
    diagnosis_run_id: Mapped[str | None]
    actor: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PlanWatch(Base):
    __tablename__ = "attribution_plan_watches"
    plan_id: Mapped[str] = mapped_column(ForeignKey("attribution_plans.id"), primary_key=True)
    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), primary_key=True, index=True)
    watch_version: Mapped[int]
    version: Mapped[int]


class PlanFeedback(Base):
    __tablename__ = "attribution_plan_feedback"
    __table_args__ = (UniqueConstraint("run_id", "node_id", "actor"),)
    id: Mapped[str] = mapped_column(primary_key=True, default=new_id)
    plan_id: Mapped[str] = mapped_column(ForeignKey("attribution_plans.id"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("attribution_plan_runs.id"))
    node_id: Mapped[str]
    decision: Mapped[str]
    comment: Mapped[str]
    actor: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
