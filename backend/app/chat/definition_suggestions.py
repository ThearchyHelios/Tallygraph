"""Tie user-adopted edits to verified suggestions without persisting the full prompt."""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.auth import audit
from app.chat import definition_assistant
from app.chat.definitions import Entry, UNAVAILABLE, directory
from app.data import metric_maintenance
from app.db.models import AuditEvent

KIND = "definition_suggestion"
ACTION = "definition.suggest"


async def _facts(session: AsyncSession, entry: Entry) -> tuple[dict, dict]:
    current = await entry.detail(session)
    fields = {k: v for k, v in current.items() if isinstance(v, str)}
    options = await metric_maintenance.options(session, entry.metric) if entry.metric else {}
    return fields, options


async def recommend(session: AsyncSession, entry: Entry, source_ids: list[str], actor: str | None,
                    message: str) -> dict[str, Any]:
    ref = entry.ref
    current, options = await _facts(session, entry)
    try:
        result = await definition_assistant.suggest(session, current=current, options=options, message=message)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None

    # The model call releases its read transaction. Check the scope and facts again after the wait.
    live = next((e for e in await directory(session, source_ids) if e.ref == ref), None)
    if not live or await _facts(session, live) != (current, options):
        raise HTTPException(409, UNAVAILABLE)
    result["suggestion_id"] = ""
    if result["changes"]:
        result["suggestion_id"] = uuid4().hex
        await audit.record(session, ACTION, KIND, result["suggestion_id"], actor=actor, data={
            "base": ref, "user_id": deps.current_principal().user_id, **result,
        })
        await session.commit()
    return result


async def evidence(session: AsyncSession, ref: str, actor: str | None, suggestion_id: str,
                   adopted: list[str], changed: dict[str, str]) -> dict:
    if not suggestion_id and not adopted:
        return {}
    row = await session.scalar(select(AuditEvent).filter_by(
        subject_id=suggestion_id, subject_kind=KIND, action=ACTION, actor=actor,
    ))
    p = deps.current_principal()
    if (not row or row.verified != p.verified or row.data["user_id"] != p.user_id or row.data["base"] != ref
            or not adopted or not set(adopted).issubset(row.data["changes"])):
        raise HTTPException(409, "建议已失效，请重新生成或手工编辑。")
    source = row.data
    fields = {}
    for key in adopted:
        if key in changed:
            fields[key] = dict(reason=source["reasons"][key], citation=source["citations"][key],
                               revised=source["changes"][key] != changed[key])
    if not fields:
        return {}
    return {"ai": dict(suggestion_id=suggestion_id, model_name=source["audit"]["model_name"], fields=fields)}
