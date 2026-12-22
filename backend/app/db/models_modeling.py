"""AI 业务建模与日常维护中心持久化模型（SQLite + PostgreSQL 兼容）。

设计原则：
- 严格隔离候选配置（ModelingCandidate）与现网生效配置（SemanticMetric / CanonicalEntity / MetricWatch），
  避免「独立语义指标保存即生效」导致未审核或对账失败的候选污染线上问数与监控。
- 复用既有对象 ID（DataSource / Document / SemanticMetric / CanonicalEntity / MetricWatch），不重复建后台。
- 遵循 `app.db.base` 双库移植约定：JSON 统一用 PortableJSON，唯一键与索引均落在标量列上。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UTCDateTime, new_id, utcnow

MODELING_WORKSPACE_STATUSES = (
    "draft",
    "analyzing",
    "awaiting_confirmation",
    "verified",
    "published",
    "archived",
)
MODELING_DOC_ROLES = (
    "business_spec",
    "reference_answer",
    "data_dictionary",
    "supplement",
)
MODELING_CANDIDATE_KINDS = (
    "metric",
    "entity",
    "factor_link",
    "upstream_driver",
    "entity_relation",
    "event_binding",
    "business_rule",
    "unknown_code",
)
MODELING_CANDIDATE_STATUSES = (
    "proposed",
    "conflict",
    "confirmed",
    "verified",
    "rejected",
    "deferred",
    "delegated_to_tech",
    "published",
)
MODELING_VERIFICATION_STATUSES = (
    "unverified",
    "verified",
    "failed",
    "not_applicable",
)
MODELING_QUESTION_STATUSES = (
    "open",
    "answered",
    "deferred",
    "delegated",
    "rejected",
    "withdrawn",
)


class ModelingWorkspace(Base, TimestampMixin):
    """一次可恢复的 AI 业务建模与日常维护任务空间。"""

    __tablename__ = "modeling_workspaces"
    __table_args__ = (
        Index("ix_modeling_workspaces_owner_status", "owner", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    domain_label: Mapped[str] = mapped_column(String(120), default="")
    #: draft | analyzing | awaiting_confirmation | verified | published | archived
    status: Mapped[str] = mapped_column(String(32), default="draft")
    #: 关联的已授权数据源 ID 列表
    source_ids: Mapped[list[Any]] = mapped_column(default=list)
    owner: Mapped[str] = mapped_column(String(120), default="")
    #: 乐观锁修订号（所有发布/编辑变更校验）
    revision: Mapped[int] = mapped_column(Integer, default=1)
    #: 最近一次成功发布的快照版本号
    active_snapshot_version: Mapped[int] = mapped_column(Integer, default=0)
    #: 分步进度与断点恢复轨迹：[{key, label, status, detail, error?}]
    progress_steps: Mapped[list[Any]] = mapped_column(default=list)
    #: 最近一次分析汇总（候选数、冲突数、AI 状态、离线标注等）
    last_analysis_summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)


class ModelingSourceDoc(Base, TimestampMixin):
    """建模任务挂载的业务资料（业务规范 / 参考答案报表 / 数据字典 / 补充说明）。"""

    __tablename__ = "modeling_source_docs"
    __table_args__ = (
        UniqueConstraint("workspace_id", "content_hash", "version_label"),
        Index("ix_modeling_source_docs_ws_group", "workspace_id", "doc_group_key"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("modeling_workspaces.id", ondelete="CASCADE"), index=True
    )
    #: business_spec | reference_answer | data_dictionary | supplement
    doc_role: Mapped[str] = mapped_column(String(32), default="business_spec")
    #: 同份文档多次迭代共享的逻辑组键（如 "teep_spec" -> v1 / v2 三方比对）
    doc_group_key: Mapped[str] = mapped_column(String(120), default="")
    version_label: Mapped[str] = mapped_column(String(32), default="v1")
    title: Mapped[str] = mapped_column(String(240))
    filename: Mapped[str] = mapped_column(String(240), default="")
    content_hash: Mapped[str] = mapped_column(String(64))
    attachment_id: Mapped[str | None] = mapped_column(String(64), default=None)
    kb_document_id: Mapped[str | None] = mapped_column(String(64), default=None)
    raw_text: Mapped[str] = mapped_column(Text, default="")
    #: 解析出的表格/工作表行（含 sheet/row/cell 定位，用于独立参考答案对账）
    structured_tables: Mapped[list[Any]] = mapped_column(default=list)
    #: 来源元数据（页码/工作表清单/上传者/文档类型）
    source_meta: Mapped[dict[str, Any]] = mapped_column(default=dict)
    parse_status: Mapped[str] = mapped_column(String(24), default="parsed")
    created_by: Mapped[str] = mapped_column(String(120), default="")


class ModelingCandidate(Base, TimestampMixin):
    """与现网生效配置严格隔离的业务建模候选（指标、对象、因子、关系、事件、规则、未知编码）。"""

    __tablename__ = "modeling_candidates"
    __table_args__ = (
        UniqueConstraint("workspace_id", "kind", "candidate_key"),
        Index("ix_modeling_candidates_ws_kind", "workspace_id", "kind", "status"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("modeling_workspaces.id", ondelete="CASCADE"), index=True
    )
    #: metric | entity | factor_link | upstream_driver | entity_relation | event_binding | business_rule | unknown_code
    kind: Mapped[str] = mapped_column(String(32))
    candidate_key: Mapped[str] = mapped_column(String(128))
    label: Mapped[str] = mapped_column(String(240))
    #: proposed | conflict | confirmed | verified | rejected | deferred | delegated_to_tech | published
    status: Mapped[str] = mapped_column(String(32), default="proposed")
    #: unverified | verified | failed | not_applicable
    verification_status: Mapped[str] = mapped_column(String(24), default="unverified")
    #: math_identity | statistical_association | field_confirmed_cause | business_rule | data_mapping
    epistemic_type: Mapped[str] = mapped_column(String(32), default="business_rule")
    #: 适用范围限制（如单班成立、跨产线汇总不成立时记录 rollup_closure_verified=False）
    applicable_scope: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 候选定义体：业务摘要字段 + 隔离在 `technical` 内的底层物理映射（普通业务员不展示 technical）
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: B 基线（上次接受/发布时的字段快照，用于新版规范三方比对保护本地已核准修改）
    baseline_payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 被业务/管理员显式本地覆盖的字段路径列表（新版文档不得静默覆盖）
    local_override_fields: Mapped[list[Any]] = mapped_column(default=list)
    #: 来源追溯：[{doc_id, doc_title, version_label, location, excerpt, probe_evidence?}]
    provenance: Mapped[list[Any]] = mapped_column(default=list)
    #: 并排试算与独立参考值对账报告
    verification_report: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 发布后对应的权威对象键（SemanticMetric.key 或 CanonicalEntity.key）
    target_ref: Mapped[str] = mapped_column(String(128), default="")
    blocks_formal_alert: Mapped[bool] = mapped_column(Boolean, default=False)
    decision_reason: Mapped[str] = mapped_column(Text, default="")
    decided_by: Mapped[str | None] = mapped_column(String(120), default=None)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class ModelingQuestion(Base, TimestampMixin):
    """AI 主动生成的业务待确认问题卡片（纯业务语言、带原文出处、样例差异、支持撤回与转交）。"""

    __tablename__ = "modeling_questions"
    __table_args__ = (
        UniqueConstraint("workspace_id", "question_key"),
        Index("ix_modeling_questions_ws_status", "workspace_id", "status", "assigned_role"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("modeling_workspaces.id", ondelete="CASCADE"), index=True
    )
    question_key: Mapped[str] = mapped_column(String(128))
    #: conflict | business_rule | grain_closure | event_mapping | new_object | unknown_code | v2_diff
    category: Mapped[str] = mapped_column(String(32), default="conflict")
    priority: Mapped[str] = mapped_column(String(16), default="high")  # high | medium | low
    #: business_owner | domain_owner | tech_builder
    assigned_role: Mapped[str] = mapped_column(String(32), default="business_owner")
    title: Mapped[str] = mapped_column(String(300))
    business_context: Mapped[str] = mapped_column(Text, default="")
    recommended_option: Mapped[str] = mapped_column(String(64), default="")
    #: [{key, label, business_effect, sample_value?, applies_patch?}]
    options: Mapped[list[Any]] = mapped_column(default=list)
    #: 原文依据：[{doc_id, doc_title, version_label, location, excerpt}]
    provenance: Mapped[list[Any]] = mapped_column(default=list)
    #: 样例差异对照（如按生产日 vs 按登记日计算出的真实样本差额）
    sample_comparison: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 影响范围（受影响候选键、指标、监控任务与报表）
    impact_summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 仅阻断受影响的候选键（不阻断无关候选）
    blocks_candidate_keys: Mapped[list[Any]] = mapped_column(default=list)

    #: open | answered | deferred | delegated | rejected | withdrawn
    status: Mapped[str] = mapped_column(String(24), default="open")
    selected_option: Mapped[str | None] = mapped_column(String(64), default=None)
    custom_answer: Mapped[str] = mapped_column(Text, default="")
    answer_reason: Mapped[str] = mapped_column(Text, default="")
    answered_by: Mapped[str | None] = mapped_column(String(120), default=None)
    answered_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    #: 用于撤回（withdraw）与完整审计轨迹
    previous_answer: Mapped[dict[str, Any]] = mapped_column(default=dict)
    audit_log: Mapped[list[Any]] = mapped_column(default=list)
    revision: Mapped[int] = mapped_column(Integer, default=1)


class ModelingPublishSnapshot(Base):
    """原子发布与安全回退快照（支持幂等去重、并发冲突拦截与历史可追溯）。"""

    __tablename__ = "modeling_publish_snapshots"
    __table_args__ = (
        UniqueConstraint("workspace_id", "request_id"),
        Index("ix_modeling_publish_ws_ver", "workspace_id", "snapshot_version"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("modeling_workspaces.id", ondelete="CASCADE"), index=True
    )
    snapshot_version: Mapped[int] = mapped_column(Integer)
    #: publish | rollback
    action: Mapped[str] = mapped_column(String(24), default="publish")
    request_id: Mapped[str] = mapped_column(String(128))
    #: pending | committed | failed | rolled_back
    status: Mapped[str] = mapped_column(String(24), default="pending")
    selected_candidate_keys: Mapped[list[Any]] = mapped_column(default=list)
    #: 发布前被修改的现网权威配置快照（用于故障恢复与安全回退）
    previous_live_state: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 本次生效变更明细（新建/更新的指标、实体、受影响监控切换明细）
    applied_summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    rolled_back_from_version: Mapped[int | None] = mapped_column(Integer, default=None)
    reason: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(120), default="")
    actor_role: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
