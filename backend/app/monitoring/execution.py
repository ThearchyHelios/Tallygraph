"""Bind saved watches once, before activation, historical simulation or a live read."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.data.entities import confirmed_bindings, confirmed_relations, list_entities
from app.data.semantic_metrics import confirmed_metric_links
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.db.models_monitoring import MetricWatchVersion
from app.monitoring.diagnose import resolve_diagnosis_scope
from app.monitoring.evaluator import opt_int
from app.monitoring.quality import _canonical_sha256, snapshot_metric_definition
from app.monitoring.watch_access import connection_matches, matches
from app.semantics.execution import MetricUnavailable, SourceUnavailable, execution_access, live_metrics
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


def calculation_dependencies(metric: SemanticMetric, entities: list) -> str:
    """Freeze only mappings still used live. Event streams have their own immutable snapshot."""
    def calculations(items):
        # Audit-only metadata changes have no effect on membership, joins or filters.
        exclude = {"id", "note", "reason", "source", "updated_at", "updated_by", "probe_evidence"}
        return [{k: v for k, v in row.items() if k not in exclude} for row in items]

    dimensions = [d for d in metric.dimensions or () if isinstance(d, dict)]
    keys = {d["entity_key"] for d in dimensions if d.get("entity_key")}
    columns = {str(d.get("column") or d.get("key") or "").rsplit(".", 1)[-1] for d in dimensions}
    dependencies = []
    for entity in entities:
        bindings = confirmed_bindings(entity, source_id=metric.source_id)
        if entity.key not in keys and not any(
            b.get("table_name") == metric.table_name and b.get("column_name") in columns for b in bindings
        ):
            continue
        dependencies.append(dict(key=entity.key, bindings=calculations(bindings), members=entity.members,
                                 relations=calculations(confirmed_relations(entity))))
    return _canonical_sha256([calculations(confirmed_metric_links(metric)), sorted(dependencies, key=lambda e: e["key"])])


def matches_definition(metric, snapshot, version, dependencies: str | None = None) -> bool:
    if metric.status != "enabled" or version.definition_hash != snapshot.definition_hash:
        return False
    config = version.rule_config or {}
    meta = config.get("_frozen_event_policy_meta") or {}
    if meta.get("authoritative") and meta.get("calculation_dependencies"):
        return (isinstance(config.get("_frozen_event_policy"), dict)
                and meta["calculation_dependencies"] == dependencies)
    # Older snapshots included the entire entity catalog when no entity was bound.
    # A change to an unrelated business object must not invalidate such watches.
    linked = any(dim.get("entity_key") for dim in metric.dimensions or [] if isinstance(dim, dict))
    return not linked or snapshot.dependency_hash == version.dependency_hash


async def bind_watch(session: AsyncSession, version: MetricWatchVersion, principal: Any,
                     *, require_actor: bool = False) -> BoundWatch:
    actor, _, allowed = await execution_access(session, principal, require_explicit=require_actor)
    try:
        binding = (await live_metrics(session, [version.metric_key], permitted_source_ids=allowed))[version.metric_key]
    except SourceUnavailable as exc:
        raise SourceChanged("原数据来源不可用或连接已变更，请重新核对数据来源。") from exc
    except MetricUnavailable as exc:
        raise WatchBindingConflict("原指标已不存在或停用，请选择仍在使用的口径并保存新版本。") from exc
    source, metric = binding.source, binding.metric
    if source.id != version.source_id or not connection_matches(version.rule_config, source):
        raise SourceChanged("原数据来源不可用或连接已变更，请重新核对数据来源。")
    if not matches(version.rule_config, source, principal):
        raise PermissionError("来源的读取范围已变更，请重新核准监控版本。")
    entities = await list_entities(session)
    snap = snapshot_metric_definition(metric, entities=entities, timezone_name=version.timezone)
    if not matches_definition(metric, snap, version, calculation_dependencies(metric, entities)):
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
