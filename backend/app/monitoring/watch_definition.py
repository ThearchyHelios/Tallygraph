"""Resolve a selection from the business directory against current monitoring grants."""
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.coded import CodedHTTPException
from app.semantics.directory import metric_entries
from app.monitoring.diagnose import authorize_diagnosis_access


async def watch_definition(session: AsyncSession, ref: str, *, key: str | None = None) -> dict:
    # A workflow with the same display name cannot substitute for an independent metric.
    for entry in await metric_entries(session, keys=[key] if key is not None else None):
        metric = entry.metric
        if entry.ref != ref or metric is None or key is not None and metric.key != key:
            continue
        try:
            await authorize_diagnosis_access(session, metric=metric, principal=deps.current_principal())
        except PermissionError:
            break
        return dict(metric_key=metric.key, name=entry.name, caption=entry.label, edition=metric.version)
    raise CodedHTTPException(409, "所选口径已变更或无法用于跟踪，请返回目录重新选择。", "watch_definition_changed")
