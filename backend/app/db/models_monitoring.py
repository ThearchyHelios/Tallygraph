"""指标持续追踪、版本化监控与异常事件领域模型。

严格遵守 SQLite / PostgreSQL 双引擎兼容约定：
- 仅依赖 `app.db.base`（不反向导入 `app.db.models`，外键一律使用表名字符串）。
- 由 `app.db.models` 末尾整模块导入，通过 `Base.metadata.create_all` 自动建表。
- JSON 列统一映射为 `PortableJSON`（PostgreSQL `json`），所有唯一约束与查询条件均落在标量/哈希列上，
  绝不对整列 JSON 做相等、去重、分组或排序比较。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UTCDateTime, new_id, utcnow

WATCH_STATES = ("draft", "shadow", "active", "paused", "archived")
OBSERVATION_GATE_STATUSES = (
    "normal",
    "warning",
    "breached",
    "recovered",
    "insufficient_history",
    "data_quality_blocked",
    "missing_data",
    "delayed_data",
    "permission_revoked",
    "source_unavailable",
)
OBSERVATION_DIAGNOSIS_STATUSES = (
    "not_needed",
    "pending",
    "claimed",
    "running",
    "completed",
    "failed",
    "retryable",
    "skipped_budget",
    "skipped_quality",
)
INCIDENT_STATES = (
    "detected",
    "ongoing",
    "escalated",
    "pending_review",
    "confirmed",
    "rejected",
    "recovered",
    "reopened",
    "closed",
    "retracted",
)
INCIDENT_RESOLUTION_STATES = ("unverified", "confirmed", "rejected", "inconclusive")
INCIDENT_ACTIONS = (
    "opened",
    "continued",
    "escalated",
    "diagnosed",
    "ack",
    "confirm",
    "reject",
    "resolve",
    "recovered",
    "reopen",
    "close",
    "superseded",
    "retracted",
    "note",
    "notify_suppressed",
    "notify_sent",
)


class MonitoringRequest(Base, TimestampMixin):
    """持久化幂等请求记录（替代进程内缓存，支持多进程与服务重启恢复）。"""

    __tablename__ = "monitoring_requests"
    __table_args__ = (
        UniqueConstraint("actor", "operation", "idempotency_key"),
        Index("ix_monitoring_requests_lease", "state", "lease_until"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    actor: Mapped[str] = mapped_column(String(120))
    operation: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    body_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20), default="pending")  # pending | completed | failed
    status_code: Mapped[int] = mapped_column(Integer, default=200)
    resource_ref: Mapped[str | None] = mapped_column(String(128), default=None)
    response_payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)


class MetricWatch(Base, TimestampMixin):
    """持续指标监控任务主记录（状态机 + 乐观锁修订号 + 调度排期）。"""

    __tablename__ = "metric_watches"
    __table_args__ = (
        Index("ix_metric_watches_state_next", "state", "next_check_at"),
        Index("ix_metric_watches_metric_key", "metric_key"),
        Index("ix_metric_watches_owner", "owner"),
        Index("ix_metric_watches_schedule", "schedule_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    owner: Mapped[str] = mapped_column(String(120), default="")
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    metric_key: Mapped[str] = mapped_column(String(128))
    #: draft | shadow | active | paused | archived
    state: Mapped[str] = mapped_column(String(20), default="draft")
    #: 当前激活的不可变配置版本号（active_revision）
    active_version: Mapped[int | None] = mapped_column(Integer, default=None)
    latest_version: Mapped[int] = mapped_column(Integer, default=0)
    #: 可选绑定既有 Schedule 记录
    schedule_id: Mapped[str | None] = mapped_column(String(32), default=None)
    #: 下一次应执行检查的 UTC 时间（调度器通过条件 UPDATE 原子认领）
    next_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    last_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    #: 在线最新已结算水位周期（例如 "2026-12-20"）；历史回放严禁修改此字段
    watermark_period: Mapped[str | None] = mapped_column(String(32), default=None)
    #: 编辑中的草稿配置（保存版本时冻结进 MetricWatchVersion）
    draft_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 乐观锁修订号，所有状态/配置变更需匹配 expected_revision
    revision: Mapped[int] = mapped_column(Integer, default=1)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)


class MetricScheduleProgress(Base):
    """当前排期的短租约与最近一次检查进度，旧任务沿用原 next_check_at 起点。"""

    __tablename__ = "metric_schedule_progress"

    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    token: Mapped[str] = mapped_column(String(32), default="")
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    as_of: Mapped[datetime] = mapped_column(UTCDateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")


class MetricSchedulePeriod(Base):
    """应检账本。按版本、业务期和对象保留原始排期，读数修订不覆盖首次检查时间。"""

    __tablename__ = "metric_schedule_periods"

    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    period_end: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope_label: Mapped[str] = mapped_column(Text, default="")
    due_at: Mapped[datetime] = mapped_column(UTCDateTime)
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    kind: Mapped[str] = mapped_column(String(24))  # scheduled | gap_backfill | skipped | incomplete
    reason: Mapped[str] = mapped_column(Text, default="")


class MetricWatchVersion(Base):
    """不可变监控配置版本：冻结指标口径指纹、作用域、规则、预算、执行主体引用与通知策略。"""

    __tablename__ = "metric_watch_versions"
    __table_args__ = (
        UniqueConstraint("watch_id", "version"),
        Index("ix_metric_watch_versions_metric", "metric_key", "definition_hash"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    metric_key: Mapped[str] = mapped_column(String(128))
    metric_version: Mapped[int] = mapped_column(Integer, default=1)
    source_id: Mapped[str] = mapped_column(String(64), default="")
    definition_hash: Mapped[str] = mapped_column(String(64))
    dependency_hash: Mapped[str] = mapped_column(String(64), default="")
    grain: Mapped[str] = mapped_column(String(20), default="day")
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Shanghai")
    scope: Mapped[dict[str, Any]] = mapped_column(default=dict)
    scope_hash: Mapped[str] = mapped_column(String(64))
    calendar_ref: Mapped[str] = mapped_column(String(120), default="")
    calendar_tags: Mapped[dict[str, Any]] = mapped_column(default=dict)
    baseline_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    rule_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    budget_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    reconcile_spec: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    schedule_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    schedule_id: Mapped[str | None] = mapped_column(String(32), default=None)
    execution_principal_ref: Mapped[str] = mapped_column(String(120), default="")
    notifications: Mapped[list[Any]] = mapped_column(default=list)
    require_verified_trust: Mapped[bool] = mapped_column(Boolean, default=False)
    rolled_back_from_version: Mapped[int | None] = mapped_column(Integer, default=None)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str | None] = mapped_column(String(120), default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MetricEventReceipt(Base):
    """每个监控版本独立消费来源事件。完成标记与观察去重、通用调度派发互不依赖。"""

    __tablename__ = "metric_event_receipts"
    watch_version_id: Mapped[str] = mapped_column(
        ForeignKey("metric_watch_versions.id", ondelete="CASCADE"), primary_key=True,
    )
    event_id: Mapped[str] = mapped_column(
        ForeignKey("trigger_events.id", ondelete="CASCADE"), primary_key=True, index=True,
    )
    state: Mapped[str] = mapped_column(String(16))  # claimed | completed | invalid
    token: Mapped[str] = mapped_column(String(32))
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    #: 首轮扫描下界，用于在重启或积压超过 24 小时后继续消费。
    covered_since: Mapped[datetime] = mapped_column(UTCDateTime)


class MetricObservation(Base, TimestampMixin):
    """单次监控观察记录（去重、并发认领租约、失败重试、数据修订取代链）。"""

    __tablename__ = "metric_observations"
    __table_args__ = (
        UniqueConstraint("watch_id", "version", "scope_hash", "period_end", "input_digest"),
        Index("ix_metric_observations_watch_period", "watch_id", "period_end", "is_replay"),
        Index("ix_metric_observations_claim", "diagnosis_status", "lease_until", "next_retry_at"),
        Index("ix_metric_observations_scope_period", "watch_id", "scope_hash", "period_end"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    scope_hash: Mapped[str] = mapped_column(String(64))
    scope_payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    period_start: Mapped[str] = mapped_column(String(32))
    period_end: Mapped[str] = mapped_column(String(32))
    base_period: Mapped[str | None] = mapped_column(String(32), default=None)
    #: 首次写入为输入指纹，后续修订包含前驱 ID。稳定内容指纹见 rule_eval.content_digest。
    input_digest: Mapped[str] = mapped_column(String(64))
    data_version_ref: Mapped[str] = mapped_column(String(128), default="")
    run_id: Mapped[str | None] = mapped_column(String(32), default=None)
    diagnosis_run_id: Mapped[str | None] = mapped_column(String(32), default=None)
    trigger_kind: Mapped[str] = mapped_column(String(24), default="scheduled")
    trigger_ref: Mapped[str | None] = mapped_column(String(128), default=None)

    metric_value: Mapped[float | None] = mapped_column(Float, default=None)
    base_value: Mapped[float | None] = mapped_column(Float, default=None)
    expected_value: Mapped[float | None] = mapped_column(Float, default=None)
    actual_base_value: Mapped[float | None] = mapped_column(Float, default=None)
    delta_vs_expected: Mapped[float | None] = mapped_column(Float, default=None)
    delta_vs_actual_base: Mapped[float | None] = mapped_column(Float, default=None)
    pct_change_vs_expected: Mapped[float | None] = mapped_column(Float, default=None)
    unit: Mapped[str] = mapped_column(String(32), default="")

    quality_status: Mapped[str] = mapped_column(String(32), default="passed")
    trust_level: Mapped[str] = mapped_column(String(40), default="unverified_observational")
    gate_status: Mapped[str] = mapped_column(String(32), default="normal")
    breached: Mapped[bool] = mapped_column(Boolean, default=False)
    consecutive_breach_count: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_recover_count: Mapped[int] = mapped_column(Integer, default=0)

    diagnosis_status: Mapped[str] = mapped_column(String(24), default="not_needed")
    claim_owner: Mapped[str | None] = mapped_column(String(120), default=None)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    next_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)

    #: 数据修订或晚到补数后指向被替代的旧观察 ID
    supersedes_id: Mapped[str | None] = mapped_column(String(32), default=None)
    is_superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    superseded_reason: Mapped[str | None] = mapped_column(String(200), default=None)
    is_replay: Mapped[bool] = mapped_column(Boolean, default=False)

    rule_eval: Mapped[dict[str, Any]] = mapped_column(default=dict)
    quality_summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MetricCascadeProgress(Base):
    """补传修订与后续重算的持久化进度。完成或被新修订取代后删除。"""

    __tablename__ = "metric_cascade_progress"
    observation_id: Mapped[str] = mapped_column(
        ForeignKey("metric_observations.id", ondelete="CASCADE"), primary_key=True,
    )
    after_period: Mapped[str] = mapped_column(String(32))
    streak_changed: Mapped[bool] = mapped_column(Boolean)


class MetricIncident(Base, TimestampMixin):
    """独立于单次 Run 的异常事件聚合记录（指标恢复与根因确认解耦管理）。"""

    __tablename__ = "metric_incidents"
    __table_args__ = (
        Index("ix_metric_incidents_watch_state", "watch_id", "state", "last_seen_at"),
        Index("ix_metric_incidents_scope_dir", "watch_id", "scope_hash", "direction", "state"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    episode_key: Mapped[str] = mapped_column(String(160), unique=True)
    watch_id: Mapped[str] = mapped_column(ForeignKey("metric_watches.id", ondelete="CASCADE"), index=True)
    watch_version: Mapped[int] = mapped_column(Integer)
    metric_key: Mapped[str] = mapped_column(String(128))
    scope_hash: Mapped[str] = mapped_column(String(64))
    scope_label: Mapped[str] = mapped_column(String(255), default="")
    direction: Mapped[str] = mapped_column(String(24), default="down")
    #: detected | ongoing | escalated | pending_review | confirmed | rejected | recovered | reopened | closed | retracted
    state: Mapped[str] = mapped_column(String(24), default="detected")
    #: unverified | confirmed | rejected | inconclusive（独立于 metric_recovered 管理）
    resolution_state: Mapped[str] = mapped_column(String(24), default="unverified")
    metric_recovered: Mapped[bool] = mapped_column(Boolean, default=False)
    recovered_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    severity: Mapped[str] = mapped_column(String(20), default="warning")  # info | warning | high | critical

    first_observation_id: Mapped[str | None] = mapped_column(String(32), default=None)
    latest_observation_id: Mapped[str | None] = mapped_column(String(32), default=None)
    first_period: Mapped[str] = mapped_column(String(32), default="")
    latest_period: Mapped[str] = mapped_column(String(32), default="")
    peak_delta: Mapped[float | None] = mapped_column(Float, default=None)
    latest_delta: Mapped[float | None] = mapped_column(Float, default=None)
    consecutive_periods: Mapped[int] = mapped_column(Integer, default=1)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    latest_diagnosis_run_id: Mapped[str | None] = mapped_column(String(32), default=None)

    summary_title: Mapped[str] = mapped_column(String(255), default="")
    summary_fact_card: Mapped[dict[str, Any]] = mapped_column(default=dict)
    investigation_summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)


class MetricIncidentEvent(Base):
    """异常事件只追加审计时间线（唯一约束防重复操作与重复通知）。"""

    __tablename__ = "metric_incident_events"
    __table_args__ = (
        UniqueConstraint("incident_id", "request_id"),
        Index("ix_metric_incident_events_timeline", "incident_id", "created_at"),
        Index("ix_metric_incident_events_notify_dedupe", "notify_dedupe_key"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    incident_id: Mapped[str] = mapped_column(ForeignKey("metric_incidents.id", ondelete="CASCADE"), index=True)
    request_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(32))
    from_state: Mapped[str] = mapped_column(String(24), default="")
    to_state: Mapped[str] = mapped_column(String(24), default="")
    actor: Mapped[str] = mapped_column(String(120), default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    evidence_refs: Mapped[list[Any]] = mapped_column(default=list)
    observation_id: Mapped[str | None] = mapped_column(String(32), default=None)
    diagnosis_run_id: Mapped[str | None] = mapped_column(String(32), default=None)
    notify_dedupe_key: Mapped[str | None] = mapped_column(String(160), default=None)
    meta: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
