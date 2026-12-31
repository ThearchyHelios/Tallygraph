"""TallyGraph Phase 5 platform persistence tables (3-DB portable: SQLite, PostgreSQL, MySQL).

Purely additive tables supporting unified cutover routing, multi-tenant isolation & quotas,
durable idempotent jobs, secret-free audit telemetry, semantic exchange receipts, and
frozen-core blind acceptance receipts. Exact case-sensitive collation (`utf8mb4_bin`) is
applied on MySQL key/scope/ID columns so `TenantA` and `tenanta` never collide or cross-read.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UTCDateTime, new_id, utcnow


def _ExactString(length: int) -> Any:
    """Case- and accent-exact VARCHAR across SQLite, PostgreSQL, and MySQL."""
    return String(length).with_variant(String(length, collation="utf8mb4_bin"), "mysql")


class TallyCutoverRoute(Base, TimestampMixin):
    """Single formal writer assignment per (tenant, space, object, purpose). Rollback edits routing only."""
    __tablename__ = "tally_cutover_routes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "space_id", "object_id", "purpose", name="uq_tally_cutover_scope"),
        CheckConstraint("writer_authority IN ('legacy','tsm2')", name="ck_tally_cutover_authority"),
        CheckConstraint("revision >= 1", name="ck_tally_cutover_rev"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    entry_id: Mapped[str] = mapped_column(_ExactString(96), unique=True)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    object_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    purpose: Mapped[str] = mapped_column(_ExactString(32))
    writer_authority: Mapped[str] = mapped_column(_ExactString(16))
    release_id: Mapped[str | None] = mapped_column(_ExactString(64), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    actor_id: Mapped[str] = mapped_column(_ExactString(128))
    body: Mapped[dict[str, Any]]
    entry_digest: Mapped[str] = mapped_column(_ExactString(64))


class TallyTenantPolicy(Base, TimestampMixin):
    """Per-(tenant, space) source/actor allowlist and hard operational quotas."""
    __tablename__ = "tally_tenant_policies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "space_id", name="uq_tally_tenant_space"),
        CheckConstraint("revision >= 1", name="ck_tally_tenant_policy_rev"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    actor_id: Mapped[str] = mapped_column(_ExactString(128))
    body: Mapped[dict[str, Any]]
    policy_digest: Mapped[str] = mapped_column(_ExactString(64))


class TallyPlatformJob(Base, TimestampMixin):
    """Durable idempotent job ledger with explicit cancellation and metering."""
    __tablename__ = "tally_platform_jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "space_id", "kind", "idempotency_key", name="uq_tally_platform_job_key"),
        CheckConstraint("state IN ('queued','running','succeeded','failed','cancelled')", name="ck_tally_job_state"),
        CheckConstraint("attempt >= 1", name="ck_tally_job_attempt"),
        Index("ix_tally_platform_job_tenant_state", "tenant_id", "space_id", "state"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(_ExactString(96), unique=True)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    actor_id: Mapped[str] = mapped_column(_ExactString(128), index=True)
    kind: Mapped[str] = mapped_column(_ExactString(32))
    idempotency_key: Mapped[str] = mapped_column(_ExactString(128))
    request_digest: Mapped[str] = mapped_column(_ExactString(64))
    state: Mapped[str] = mapped_column(_ExactString(16), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    queries_charged: Mapped[int] = mapped_column(Integer, default=0)
    rows_charged: Mapped[int] = mapped_column(Integer, default=0)
    model_calls_charged: Mapped[int] = mapped_column(Integer, default=0)
    result_record_id: Mapped[str | None] = mapped_column(_ExactString(64))
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    body: Mapped[dict[str, Any]]
    receipt_digest: Mapped[str] = mapped_column(_ExactString(64))


class TallyAuditEvent(Base):
    """Append-only structured, secret-free audit and observability telemetry."""
    __tablename__ = "tally_audit_events"
    __table_args__ = (
        Index("ix_tally_audit_tenant_day", "tenant_id", "space_id", "recorded_at"),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    event_id: Mapped[str] = mapped_column(_ExactString(96), unique=True)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    actor_id: Mapped[str] = mapped_column(_ExactString(128))
    surface: Mapped[str] = mapped_column(_ExactString(32))
    category: Mapped[str] = mapped_column(_ExactString(32), index=True)
    action: Mapped[str] = mapped_column(_ExactString(96))
    outcome: Mapped[str] = mapped_column(_ExactString(16), index=True)
    body: Mapped[dict[str, Any]]
    event_digest: Mapped[str] = mapped_column(_ExactString(64))
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class TallyExchangeRecord(Base):
    """Append-only sealed semantic exchange envelope (dbt MetricFlow / Wren MDL)."""
    __tablename__ = "tally_exchange_records"
    __table_args__ = (
        CheckConstraint("format IN ('dbt_metricflow_v1','wren_mdl_v1')", name="ck_tally_exchange_fmt"),
        CheckConstraint("direction IN ('export','import')", name="ck_tally_exchange_dir"),
        CheckConstraint(
            "equivalence IN ('full_equivalent','scoped_equivalent','roundtrip_only','unsupported')",
            name="ck_tally_exchange_eq",
        ),
    )

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    exchange_id: Mapped[str] = mapped_column(_ExactString(96), unique=True)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    actor_id: Mapped[str] = mapped_column(_ExactString(128))
    format: Mapped[str] = mapped_column(_ExactString(32))
    direction: Mapped[str] = mapped_column(_ExactString(16))
    equivalence: Mapped[str] = mapped_column(_ExactString(24))
    executable_in_tse: Mapped[bool] = mapped_column(default=False)
    source_definition_digest: Mapped[str] = mapped_column(_ExactString(64), index=True)
    body: Mapped[dict[str, Any]]
    envelope_digest: Mapped[str] = mapped_column(_ExactString(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)


class TallyBlindReceipt(Base):
    """Append-only Chapter-12 frozen-core blind enterprise acceptance receipt."""
    __tablename__ = "tally_blind_receipts"

    id: Mapped[str] = mapped_column(_ExactString(32), primary_key=True, default=new_id)
    receipt_id: Mapped[str] = mapped_column(_ExactString(96), unique=True)
    case_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    tenant_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    space_id: Mapped[str] = mapped_column(_ExactString(96), index=True)
    actor_id: Mapped[str] = mapped_column(_ExactString(128))
    frozen_core_digest: Mapped[str] = mapped_column(_ExactString(64), index=True)
    frozen_manifest_digest: Mapped[str] = mapped_column(_ExactString(64), index=True)
    accepted: Mapped[bool] = mapped_column(default=False)
    body: Mapped[dict[str, Any]]
    receipt_digest: Mapped[str] = mapped_column(_ExactString(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
