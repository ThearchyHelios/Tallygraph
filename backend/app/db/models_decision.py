"""企业决策子系统数据库表定义（由 `app/db/models.py` 末尾导入，`create_all` 自动建表）。

兼容 SQLite 与 PostgreSQL：
- 所有可筛选/排序字段使用标量列（`status`、`owner_key`、`model_id`、`turn_id` 等），
  禁止在 SQL 中对整列 JSON 做 `==`/`DISTINCT`/`GROUP BY`/`ORDER BY`（由 `tests/jsonguard.py` 守卫）。
- 三张表覆盖重构后的全部核心持久化资产：
  1. `decision_models`：受管决策模型及版本（联合主键 `model_id` + `version`）；
  2. `decision_records`：受管决策评估记录、审批关联与结果回填；
  3. `decision_worksheets`：路径 A 假设推演工作表（支持分享链接与升级为受管模型）。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class DecisionModelRow(Base, TimestampMixin):
    """受管决策模型版本表（`model_id` + `version` 联合主键）。"""

    __tablename__ = "decision_models"

    model_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True, default="1.0.0")
    title: Mapped[str] = mapped_column(String(200), default="")
    industry: Mapped[str] = mapped_column(String(80), default="", index=True)
    decision_domain: Mapped[str] = mapped_column(String(120), default="", index=True)
    #: draft | published | archived
    status: Mapped[str] = mapped_column(String(24), default="draft", index=True)
    #: builtin | custom | promoted
    source: Mapped[str] = mapped_column(String(24), default="custom")
    #: formula | solver
    compute: Mapped[str] = mapped_column(String(24), default="formula")
    created_by: Mapped[str | None] = mapped_column(String(100), default=None)
    #: 完整 `DecisionModel` JSON 文档
    body: Mapped[dict[str, Any]] = mapped_column(default=dict)


class DecisionRecordRow(Base, TimestampMixin):
    """受管决策评估与闭环追踪记录表。"""

    __tablename__ = "decision_records"

    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(80), default="", index=True)
    model_id: Mapped[str] = mapped_column(String(80), default="", index=True)
    model_version: Mapped[str] = mapped_column(String(32), default="1.0.0")
    decision_domain: Mapped[str] = mapped_column(String(120), default="", index=True)
    trigger_event: Mapped[str] = mapped_column(Text, default="")
    #: RECOMMENDED | NEEDS_INPUT | REFUSED
    status: Mapped[str] = mapped_column(String(24), default="RECOMMENDED", index=True)
    #: L1 | L2 | L3 | L4
    autonomy_level: Mapped[str] = mapped_column(String(8), default="L2")
    recommended_option_id: Mapped[str | None] = mapped_column(String(32), default=None)
    chosen_option_id: Mapped[str | None] = mapped_column(String(32), default=None)
    approval_task_id: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    #: not_submitted | pending | approved | rejected
    approval_status: Mapped[str] = mapped_column(String(24), default="not_submitted", index=True)
    owner_key: Mapped[str | None] = mapped_column(String(120), default=None, index=True)
    run_id: Mapped[str | None] = mapped_column(String(64), default=None)
    manifest_hash: Mapped[str | None] = mapped_column(String(80), default=None)
    #: 完整请求/输出快照 JSON
    body: Mapped[dict[str, Any]] = mapped_column(default=dict)
    #: 事后结果回填与偏差 JSON（未回填为 None）
    outcome: Mapped[dict[str, Any] | None] = mapped_column(default=None)


class DecisionWorksheetRow(Base, TimestampMixin):
    """路径 A 假设推演工作表持久化表（支持分享与升级为受管模型）。"""

    __tablename__ = "decision_worksheets"

    worksheet_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    problem: Mapped[str] = mapped_column(Text, default="")
    turn_id: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    owner_key: Mapped[str | None] = mapped_column(String(120), default=None, index=True)
    promoted_model_id: Mapped[str | None] = mapped_column(String(80), default=None)
    #: 完整 `Worksheet` JSON 文档
    body: Mapped[dict[str, Any]] = mapped_column(default=dict)


__all__ = [
    "DecisionModelRow",
    "DecisionRecordRow",
    "DecisionWorksheetRow",
]
