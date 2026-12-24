"""Read authorized business definitions and confirm selections for chat."""
from __future__ import annotations

from typing import Any, Sequence

from fastapi import HTTPException
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.data.metric_governance import metric_workspaces
from app.db.models import WorkflowVersion
from app.semantics.directory import Entry, UNAVAILABLE, directory
from app.semantics.metric_access import named_groups


async def read(session: AsyncSession, source_ids: Sequence[str], refs: Sequence[str]) -> list[dict[str, Any]]:
    entries = await directory(session, source_ids)
    if not refs:
        from app.chat.definition_maintenance import awaiting_review
        from app.semantics.definition_usage import index_navigation

        navigation = index_navigation(entries)
        pending_refs = await awaiting_review(session, entries)
        owners = await metric_workspaces(session, [e.metric for e in entries if e.metric])
        versions_in_scope = {(e.published[0], e.revision[1]) for e in entries if e.published}
        levels = {}
        if versions_in_scope:
            v = WorkflowVersion
            levels = {(wid, number): level for wid, number, level in await session.execute(
                select(v.workflow_id, v.version, v.level).where(tuple_(v.workflow_id, v.version).in_(versions_in_scope))
            )}
        result = []
        for entry in sorted(entries, key=lambda e: (e.name, e.label, e.ref)):
            workspace_id = owners[entry.metric.key] if entry.metric else None
            level = levels.get((entry.published[0], entry.revision[1])) if entry.published else None
            result.append({**entry.summary(workspace_id, level), "pending": entry.ref in pending_refs,
                           **navigation.get(entry.ref, {})})
        return result
    chosen = {entry.ref: entry for entry in entries}
    if len(set(refs)) != len(refs) or any(ref not in chosen for ref in refs):
        raise HTTPException(409, UNAVAILABLE)
    from app.semantics.definition_usage import directory_details
    return await directory_details(session, [chosen[ref] for ref in refs], entries)


async def select_for_question(session: AsyncSession, source_ids: Sequence[str], ref: str, question: str) -> Entry:
    """A comparison can settle a name collision, never replace the metric the user actually asks for."""
    entries = {e.ref: e for e in await directory(session, source_ids)}
    if ref not in entries:
        raise HTTPException(409, UNAVAILABLE)
    groups = named_groups(question, [(key, [e.name, *e.aliases]) for key, e in entries.items()])
    if not groups or any(ref not in group for group in groups):
        raise HTTPException(422, "请只询问已选的指标，或取消选择后重新提问。")
    return entries[ref]


async def pending(session: AsyncSession, turn_id: str, actor: str | None) -> list[dict[str, Any]]:
    """A user-editable transcript is not a source of binding information."""
    from sqlalchemy import select

    from app.api.conversations import turn_access
    from app.chat.clarification import Subject
    from app.db.models import ConversationTurn
    from app.db.models_chat import ChatTurnJob

    conversation, turn = await turn_access(session, turn_id)
    job = await session.get(ChatTurnJob, turn.id)
    latest = await session.scalar(select(ConversationTurn.id).filter_by(conversation_id=conversation.id)
                                  .order_by(ConversationTurn.seq.desc()).limit(1))
    if (conversation.kind != "chat" or conversation.archived or latest != turn.id or not job
            or job.status != "succeeded" or job.actor != actor or not job.request.get("business")):
        raise HTTPException(409, UNAVAILABLE)
    subject = Subject.load(job.request["business"])
    if (subject.selected or not 2 <= len(subject.candidates) <= 8
            or len(subject.candidates) != len(subject.options)
            or (subject.period.reason and not subject.published_choice)):
        raise HTTPException(409, UNAVAILABLE)
    scope = [s["id"] for s in job.request.get("scope") or []]
    entries = {e.revision: e for e in await directory(session, scope)}
    if any(rev not in entries for rev in subject.candidates):
        raise HTTPException(409, UNAVAILABLE)
    refs = job.request.get("choice_refs", {})
    if any(refs.get(entries[rev].native_ref, entries[rev].ref) != entries[rev].ref for rev in subject.candidates):
        raise HTTPException(409, UNAVAILABLE)
    return [{**await entries[rev].detail(session), "option": label}
            for rev, label in zip(subject.candidates, subject.options, strict=True)]
