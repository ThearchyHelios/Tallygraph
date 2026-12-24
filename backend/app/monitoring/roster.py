"""A schedule edit must preserve the approved object identities of the last saved version."""
from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import select

from app.db.models_monitoring import MetricWatchVersion
from app.monitoring.subjects import canonical_scope_hash, extract_monitoring_target


class RosterInvalid(ValueError):
    pass


async def inherit_roster(session, watch_id, metric, scope, target, raw, definition_hash):
    """Return previously frozen members, never names supplied by a client."""
    previous = None
    if watch_id:
        row = await session.scalar(select(MetricWatchVersion).filter_by(watch_id=watch_id)
                                   .order_by(MetricWatchVersion.version.desc()).limit(1))
        if (row and row.metric_key == metric.key and row.source_id == metric.source_id
                and row.definition_hash == definition_hash and canonical_scope_hash(row.scope) == canonical_scope_hash(scope)):
            known = extract_monitoring_target(rule_config=row.rule_config)
            if (known["mode"] != "overall" and known["split_by"] == target["split_by"]
                    and known["include_parent_dims"] == target["include_parent_dims"]):
                previous = known

    frozen = previous["object_snapshot"] if previous else []
    number = previous["object_snapshot_version"] if previous else 1
    chosen = target["object_snapshot"]
    supplied = raw.get("object_snapshot") if isinstance(raw, Mapping) else None
    if supplied is None and frozen and target["new_object_policy"] == "require_approval":
        target["object_snapshot"] = chosen = frozen
    elif supplied is not None:
        if (not isinstance(supplied, list) or (frozen and not supplied) or len(chosen) != len(supplied)
                or any(not isinstance(o, dict) or len(o) != len(v) for o, v in zip(supplied, chosen, strict=True))):
            raise RosterInvalid("请核对名单并保留至少一个完整的对象。")
    selected = {canonical_scope_hash(item) for item in chosen}
    if len(selected) != len(chosen) or len(chosen) > target["max_objects"]:
        raise RosterInvalid("名单中存在重复项或超过跟踪数量上限，请重新核对。")
    existing = {canonical_scope_hash(item) for item in frozen}
    target["object_snapshot_version"] = number + int(bool(existing) and selected != existing)
    return existing


def validate_roster(target, existing, result):
    if not result["split_dims"]:
        return
    allowed = existing.union(result["observed_scope_hashes"])
    if any(canonical_scope_hash(row) not in allowed for row in target["object_snapshot"]):
        raise RosterInvalid("有对象已经不在当前可选范围内，请刷新并重新核对。")
    if result["truncated"] and target["new_object_policy"] == "require_approval":
        raise RosterInvalid("可选对象超过跟踪数量上限，请先缩小范围或调整上限。")
