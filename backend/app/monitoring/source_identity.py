"""Stable monitoring connection identity, separate from data freshness and catalog metadata."""
from __future__ import annotations

from app.semantics.identity import source_revision as source_revision


async def watch_actor_allowed(session, context, sources) -> bool:
    """A reader's own permissions cannot replace a revoked watch execution identity."""
    from sqlalchemy import select

    from app.api import deps
    from app.data.rls import rls_cache_tag
    from app.data.semantic_metrics import authorized_metric_source_ids
    from app.db.models_monitoring import MetricWatchVersion
    from app.monitoring.worker import _resolve_watch_principal

    if not context.get("watch_id"):
        return not context.get("observation_id")
    saved_actor = context.get("watch_actor_id")
    if deps.auth_mode() == "off":
        return not saved_actor
    version = await session.scalar(select(MetricWatchVersion).where(
        MetricWatchVersion.watch_id == context["watch_id"],
        MetricWatchVersion.version == context.get("watch_version"),
    ).execution_options(populate_existing=True))
    if not version or version.source_id != context["source_id"] or version.metric_key != context["metric_key"]:
        return False
    try:
        actor = await _resolve_watch_principal(session, version)
    except PermissionError:
        return False
    if (not isinstance(actor, deps.Principal) or not actor.verified
            or (saved_actor and saved_actor != actor.user_id)):
        return False
    if not actor.at_least("builder"):
        allowed = await authorized_metric_source_ids(session, actor)
        if not all(source.id in allowed for source in sources):
            return False
    return all(rls_cache_tag(source, actor) == context["source_policies"][source.id]["rls"] for source in sources)


def is_dispatch_source(source, context, principal) -> bool:
    """Validate the exact ORM object leaving the app transaction for an authorized read."""
    from app.data.engine import masked_columns
    from app.data.rls import rls_cache_tag

    if not source or not source.enabled or source.id != context["source_id"]:
        return False
    saved = context["source_policies"].get(source.id) or {}
    return (source_revision(source) == saved.get("connection_revision")
            and source.current_snapshot_id == saved.get("snapshot_revision")
            and sorted(masked_columns(source.options)) == saved.get("masked")
            and rls_cache_tag(source, principal) == saved.get("rls"))
