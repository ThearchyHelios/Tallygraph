"""TallyGraph outer-layer Batch Multi-Metric x Cross-Database Modeling tables.

Purely additive 3-DB portable tables (SQLite, PostgreSQL, MySQL) sitting strictly
outside the frozen TSM/TSE/TAE core and outside immutable release/study tables.
Each batch decomposes a multi-metric specification into a layered DAG of leaf and
composite items, retrieves ranked cross-DB candidate tables (<= 12 per leaf), and
launches real isolated TallyStudy sessions through the existing learning pipeline.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import CheckConstraint, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, new_id
from app.db.models_tally_v5 import _ExactString


class TallyModelingBatch(Base, TimestampMixin):
    """Owner-scoped multi-metric, cross-database modeling plan."""

    __tablename__ = "tally_modeling_batches"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','ready','running','awaiting_review','completed','archived')",
            name="ck_tally_batch_status",
        ),
        CheckConstraint("revision >= 1", name="ck_tally_batch_rev"),
        Index("ix_tally_batch_actor_updated", "actor_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    actor_id: Mapped[str] = mapped_column(_ExactString(128), index=True)
    name: Mapped[str] = mapped_column(_ExactString(180))
    zone: Mapped[str] = mapped_column(_ExactString(80))
    status: Mapped[str] = mapped_column(_ExactString(24), default="ready", index=True)
    raw_spec: Mapped[str] = mapped_column(Text, default="")
    source_ids: Mapped[list[Any]] = mapped_column(default=list)
    conformed_dimensions: Mapped[list[Any]] = mapped_column(default=list)
    warnings: Mapped[list[Any]] = mapped_column(default=list)
    plan_digest: Mapped[str] = mapped_column(_ExactString(64))
    revision: Mapped[int] = mapped_column(Integer, default=1)


class TallyModelingBatchItem(Base, TimestampMixin):
    """One decomposed metric inside a batch plan, linked to a real TallyStudy when launched."""

    __tablename__ = "tally_modeling_batch_items"
    __table_args__ = (
        UniqueConstraint("batch_id", "metric_key", name="uq_tally_batch_metric_key"),
        CheckConstraint("kind IN ('leaf','composite')", name="ck_tally_batch_item_kind"),
        CheckConstraint("layer >= 0 AND layer <= 16", name="ck_tally_batch_item_layer"),
        CheckConstraint(
            "status IN ('planned','ready','launching','studying','needs_clarification',"
            "'needs_registration','needs_trial','ready_to_submit','draft_pending_review',"
            "'published','failed','skipped')",
            name="ck_tally_batch_item_status",
        ),
        Index("ix_tally_batch_item_batch_layer", "batch_id", "layer"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    batch_id: Mapped[str] = mapped_column(_ExactString(32), index=True)
    actor_id: Mapped[str] = mapped_column(_ExactString(128), index=True)
    metric_key: Mapped[str] = mapped_column(_ExactString(96))
    name: Mapped[str] = mapped_column(_ExactString(180))
    kind: Mapped[str] = mapped_column(_ExactString(16), default="leaf")
    layer: Mapped[int] = mapped_column(Integer, default=0)
    unit: Mapped[str] = mapped_column(_ExactString(40), default="")
    dimensions: Mapped[list[Any]] = mapped_column(default=list)
    materials: Mapped[str] = mapped_column(Text, default="")
    depends_on: Mapped[list[Any]] = mapped_column(default=list)
    external_release_ids: Mapped[list[Any]] = mapped_column(default=list)
    recommended_sources: Mapped[list[Any]] = mapped_column(default=list)
    selected_sources: Mapped[list[Any]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(_ExactString(24), default="planned", index=True)
    study_id: Mapped[str | None] = mapped_column(_ExactString(32), index=True, default=None)
    draft_id: Mapped[str | None] = mapped_column(_ExactString(32), default=None)
    release_id: Mapped[str | None] = mapped_column(_ExactString(32), index=True, default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    diagnostics: Mapped[dict[str, Any]] = mapped_column(default=dict)
