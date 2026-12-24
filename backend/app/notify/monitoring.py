"""A watch may bind a specific revision of an explicitly subscribed organization channel."""
from __future__ import annotations

import re
from collections import Counter

from app.core.artifact_store import canonical_json, content_hash
from app.core.crypto import decrypt
from app.db.models import NotifyChannel
from app.notify import core, mail, service

EVENT = "monitoring.incident"


def _revision(row: NotifyChannel) -> str:
    # Updating an address or rotating credentials invalidates the previous consent.
    return content_hash(canonical_json([row.id, row.updated_at, row.name, row.format, row.url, row.secret]))


async def _available(session) -> list[NotifyChannel]:
    rows = await service._channels(session, EVENT, None, [])
    active = []
    smtp = None
    for row in rows:
        if row.scope != "global" or row.format not in core.CHANNEL_FORMATS or not row.name.strip():
            continue
        if re.search(r"://|@|www\.|[a-z0-9-]+\.[a-z]{2,}", row.name, re.I):
            continue
        address = decrypt(row.url)
        if not address or (row.secret and not decrypt(row.secret)):
            continue
        try:
            if row.format == "email":
                if smtp is None:
                    smtp = await mail.load_config(session)
                if not (smtp.enabled and smtp.ready and mail.parse_recipients(address)):
                    continue
            elif core.format_problem(row.format, core.check_url(address)):
                continue
        except ValueError:
            continue
        active.append(row)
    counts = Counter((row.name.strip().casefold(), row.format) for row in active)
    distinct = [row for row in active if counts[row.name.strip().casefold(), row.format] == 1]
    return sorted(distinct, key=lambda item: (item.name, item.id))


async def choices(session) -> list[dict[str, str]]:
    return [dict(id=row.id, name=row.name, format=row.format, revision=_revision(row))
            for row in await _available(session)]


async def selected(session, bindings) -> list[NotifyChannel]:
    """Fail closed on malformed, duplicated, revoked or legacy references."""
    if not isinstance(bindings, list) or not bindings:
        return []
    authorized = {row.id: row for row in await _available(session)}
    result = []
    for entry in bindings:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            return []
        row = authorized.pop(entry["id"], None)
        if row is None or entry != dict(kind="notify_channel", id=row.id, revision=_revision(row)):
            return []
        result.append(row)
    return result


def managed(bindings) -> bool:
    """Legacy dictionaries were never authorized by a channel manager."""
    return any(isinstance(item, dict) and "revision" in item for item in bindings or [])


def require_manager(principal):
    from app.api import deps

    if deps.auth_mode() != "off" and not (principal and getattr(principal, "at_least", lambda _: False)("builder")):
        raise PermissionError("只有搭建者和管理员能配置或启用组织通知渠道。")


async def deliver(session, channel: NotifyChannel, incident_id: str, *, recovered: bool) -> bool:
    # Watch names and explanation text can themselves contain confidential data.
    # Keep the notification generic. Opening the incident re-checks access.
    base = await service._base_url(session)
    message = dict(
        event=EVENT, title="监控指标已恢复" if recovered else "监控发现异常，请复核",
        ok=recovered, status="recovered" if recovered else "attention", retry=False,
        subject=dict(incident_id=incident_id),
        links=[("打开异常记录", f"{base}/monitoring/incidents/{incident_id}")] if base else [],
    )
    return await service.push_channel(channel, message, subject_kind="incident", subject_id=incident_id, event=EVENT)
