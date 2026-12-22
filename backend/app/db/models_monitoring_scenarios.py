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
