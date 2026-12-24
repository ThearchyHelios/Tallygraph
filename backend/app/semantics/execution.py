"""Resolve the exact live metric, source, authorization and revision before dispatch."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.data import semantic_metrics
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.semantics.publication import comparable_contexts

STALE = "指标口径已变更或未启用，请重新确认。"


class MetricUnavailable(ValueError):
    """The selection cannot be fulfilled by this exact live definition."""


class SourceUnavailable(MetricUnavailable):
    """The selected metric no longer has a live data source."""


@dataclass(frozen=True)
class MetricBinding:
    metric: SemanticMetric
    source: DataSource


async def execution_access(
    session: AsyncSession, principal: Any, *, require_explicit: bool, source_grants=None,
) -> tuple[str, bool, set[str] | None]:
    """Background jobs need an explicit actor. A request key cannot inherit its owner's builder role."""
    from app.auth.chat_policy import actor_name, restricted_actor

    enabled = deps.auth_mode() != "off"
    if enabled and require_explicit and principal is None:
        raise PermissionError("后台诊断必须显式提供已授权的执行主体，禁止使用缺省管理员上下文")
    restricted = (await restricted_actor(session, principal) if enabled else (
        isinstance(principal, deps.Principal) and principal.mode != "off" and not principal.at_least("builder")
    ))
    if restricted:
        source_grants = source_grants or semantic_metrics.authorized_metric_source_ids
        return actor_name(principal) or "restricted_user", True, await source_grants(session, principal)
    return actor_name(principal) or ("authenticated_user" if enabled else "monitoring_user"), False, None


def require_source(metric: SemanticMetric, permitted_source_ids: set[str] | None) -> None:
    if permitted_source_ids is not None and metric.source_id not in permitted_source_ids:
        raise PermissionError("没有权限读取所选指标，请核对应用或数据源授权。")


async def live_metrics(
    session: AsyncSession, keys: Collection[str], *, permitted_source_ids: set[str] | None,
    allow_identifier: bool = False,
) -> dict[str, MetricBinding]:
    """Pinned references accept only keys. A free tool request may also supply a unique name or ID."""
    if not keys or not all(isinstance(k, str) and k.strip() for k in keys):
        raise MetricUnavailable(STALE)
    m = SemanticMetric
    query = select(m, DataSource).outerjoin(DataSource, m.source_id == DataSource.id).execution_options(
        populate_existing=True)
    if allow_identifier:
        if len(keys) != 1:
            raise MetricUnavailable(STALE)
        value = next(iter(keys)).strip()
        condition = or_(m.key == value.lower(), m.id == value, m.name == value)
    else:
        condition = m.key.in_(keys)
    rows = (await session.execute(query.where(condition))).all()
    if allow_identifier:
        matched = [r for r in rows if r[0].key == value.lower()] or [r for r in rows if r[0].id == value]
        if not matched:
            matched = [r for r in rows if r[0].status == "enabled" and r[1] is not None and r[1].enabled
                       and (permitted_source_ids is None or r[0].source_id in permitted_source_ids)]
        if len(matched) != 1:
            raise MetricUnavailable("指标名称无法唯一确定，请从指标目录选择可用口径。")
        rows = matched
    elif len(rows) != len(set(keys)):
        raise MetricUnavailable(STALE)
    result = {}
    for row, source in rows:
        require_source(row, permitted_source_ids)
        if row.status != "enabled":
            raise MetricUnavailable(STALE)
        if not source or not source.enabled:
            raise SourceUnavailable("指标关联的数据源不可用或已停用。")
        result[row.key] = MetricBinding(row, source)
    return result


async def bind_scope(
    session: AsyncSession, scope: Mapping[str, Any], *, permitted_source_ids: set[str] | None,
) -> dict[str, MetricBinding]:
    """Validate every member before querying any member, even after a partial run or a retry."""
    items = scope.get("metrics") or (scope,)
    if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= 6:
        raise MetricUnavailable(STALE)
    if any(not isinstance(item, Mapping) or not isinstance(item.get("metric_key"), str)
           or type(item.get("metric_version")) is not int for item in items):
        raise MetricUnavailable(STALE)
    keys = [item["metric_key"] for item in items]
    if len(set(keys)) != len(keys):
        raise MetricUnavailable(STALE)
    group = await live_metrics(session, keys, permitted_source_ids=permitted_source_ids)
    for item in items:
        metric = group[item["metric_key"]].metric
        if (metric.id, metric.version) != (item.get("metric_id"), item["metric_version"]):
            raise MetricUnavailable(STALE)
    if len(group) > 1:
        if len({m.source.id for m in group.values()}) != 1 or not all(m.metric.date_column for m in group.values()):
            raise MetricUnavailable(STALE)
        await comparable_contexts(session, [m.metric for m in group.values()])
    return group
