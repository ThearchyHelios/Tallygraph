"""Bind saved watches once, before activation, historical simulation or a live read."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.entities import list_entities
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatchVersion
from app.monitoring.diagnose import authorize_diagnosis_access, resolve_diagnosis_scope
from app.monitoring.evaluator import opt_int
from app.monitoring.quality import snapshot_metric_definition
from app.monitoring.watch_access import connection_matches, matches
from app.semantics.windows import history_start


class WatchBindingConflict(ValueError):
    code = "definition_hash_drifted"


class SourceChanged(WatchBindingConflict):
    code = "source_unavailable"


@dataclass(frozen=True)
class BoundWatch:
    metric: SemanticMetric
    source: DataSource
    entities: list
    scope: dict
    scope_label: str
    actor: str


def matches_definition(metric, snapshot, version) -> bool:
    if metric.status != "enabled" or version.definition_hash != snapshot.definition_hash:
        return False
    # Older snapshots included the entire entity catalog when no entity was bound.
    # A change to an unrelated business object must not invalidate such watches.
    linked = any(dim.get("entity_key") for dim in metric.dimensions or [] if isinstance(dim, dict))
    return not linked or snapshot.dependency_hash == version.dependency_hash


async def bind_watch(session: AsyncSession, version: MetricWatchVersion, principal: Any,
                     *, require_actor: bool = False) -> BoundWatch:
    # A display name or an id that happens to match a deleted key is not a substitute.
    metric = await session.scalar(select(SemanticMetric).where(
        SemanticMetric.key == version.metric_key).execution_options(populate_existing=True))
    if metric is None:
        raise WatchBindingConflict("原指标已不存在，请选择仍在使用的口径并保存新版本。")
    actor, _, _ = await authorize_diagnosis_access(
        session, metric=metric, principal=principal, require_explicit_when_auth_on=require_actor)
    source = await session.get(DataSource, metric.source_id, populate_existing=True)
    if (source is None or not source.enabled or source.id != version.source_id
            or not connection_matches(version.rule_config, source)):
        raise SourceChanged("原数据来源不可用或连接已变更，请重新核对数据来源。")
    if not matches(version.rule_config, source, principal):
        raise PermissionError("来源的读取范围已变更，请重新核准监控版本。")
    entities = await list_entities(session)
    snap = snapshot_metric_definition(metric, entities=entities, timezone_name=version.timezone)
    if not matches_definition(metric, snap, version):
        raise WatchBindingConflict(
            f"版本 v{version.version} 的指标口径或关联对象已变更或停用。"
            "可查看原检查记录，使用新口径请另存版本并重新回放。")
    try:
        scope, label = resolve_diagnosis_scope(
            metric, source_name=source.name, dialect=source.kind, raw_scope=version.scope or {}, strict=True)
    except ValueError as exc:
        raise WatchBindingConflict("原统计范围已失效，请重新确认范围并保存新版本。") from exc
    return BoundWatch(metric, source, entities, scope, label, actor)


def watch_history_start(start: date, grain: str, baseline: dict) -> date:
    days = max(opt_int(baseline, "lookback_weeks", 8) * 7 + 7,
               opt_int(baseline, "lookback_periods", 14) + 7,
               380 if baseline.get("kind") == "yoy_same_period" else 35)
    periods = max(opt_int(baseline, "lookback_periods", 14), opt_int(baseline, "lag_periods", 1))
    return history_start(start, grain, days, periods + 1)
