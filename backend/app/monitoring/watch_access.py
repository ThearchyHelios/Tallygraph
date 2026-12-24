"""Read-time access to stored watch results, before pagination or aggregation."""
from __future__ import annotations

from sqlalchemy import select

from app.core.artifact_store import canonical_json, content_hash
from app.data.engine import masked_columns
from app.data.rls import rls_cache_tag
from app.data.semantic_metrics import authorized_metric_source_ids
from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.source_identity import source_revision
from app.db.models_monitoring import MetricWatch, MetricWatchVersion

BOUNDARY = "_source_access"


def source_access(source, principal):
    # Only a server-generated fingerprint is persisted. Neither scopes nor SQL
    # from a request may override the identity used by the execution worker.
    return {
        "connection": source_revision(source),
        "policy": content_hash(canonical_json([
            rls_cache_tag(source, principal), sorted(masked_columns(source.options)),
        ])),
    }


def connection_matches(config, source):
    saved = (config or {}).get(BOUNDARY)
    return saved is None or (isinstance(saved, dict) and saved.get("connection") == source_revision(source))


def matches(config, source, principal):
    saved = (config or {}).get(BOUNDARY)
    if saved is None:
        # Pre-V2 rows have no record of an effective row/column policy.
        return not rls_cache_tag(source, principal) and not masked_columns(source.options)
    return saved == source_access(source, principal)


async def freeze_access(session, key, principal):
    source = await session.scalar(select(DataSource).join(
        SemanticMetric, SemanticMetric.source_id == DataSource.id
    ).where(SemanticMetric.key == key).execution_options(populate_existing=True))
    if not source or not source.enabled:
        raise PermissionError("来源已变更，请重新核对指标。")
    return source_access(source, principal)


async def visible_watch_ids(session, principal, *, watch_id=None, candidate_ids=None):
    # Observations can be present without a report. Check the underlying
    # versions, including history, before accepting the watch as a whole.
    stmt = (select(MetricWatch.id, MetricWatch.draft_config, DataSource,
                   MetricWatchVersion.source_id, MetricWatchVersion.rule_config)
            .join(SemanticMetric, SemanticMetric.key == MetricWatch.metric_key)
            .join(DataSource, DataSource.id == SemanticMetric.source_id)
            .outerjoin(MetricWatchVersion, MetricWatchVersion.watch_id == MetricWatch.id)
            .where(DataSource.enabled.is_(True)).execution_options(populate_existing=True))
    if watch_id is not None:
        stmt = stmt.where(MetricWatch.id == watch_id)
    if candidate_ids is not None:
        if not candidate_ids:
            return []
        stmt = stmt.where(MetricWatch.id.in_(candidate_ids))
    if principal.mode != "off" and not principal.at_least("builder"):
        if not principal.username:
            return []
        sources = await authorized_metric_source_ids(session, principal)
        stmt = stmt.where(MetricWatch.owner == principal.username, DataSource.id.in_(sources))
    allowed, denied = set(), set()
    for wid, draft, source, pinned, rule in await session.execute(stmt):
        if ((pinned is not None and (pinned != source.id or not matches(rule, source, principal)))
                or (pinned is None and not matches(draft, source, principal))):
            denied.add(wid)
        else:
            allowed.add(wid)
    return sorted(allowed - denied)


async def visible_watch(session, watch, principal):
    return bool(watch and await visible_watch_ids(session, principal, watch_id=watch.id))
