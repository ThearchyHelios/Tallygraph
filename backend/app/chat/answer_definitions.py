"""Return the exact, still-current definitions behind a reader's sealed answer."""
from __future__ import annotations

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.conversations import turn_access, turn_run_id
from app.chat import attribution_scope
from app.db.models import ConversationTurn, Run
from app.db.models_chat import ChatTurnJob
from app.semantics.directory import Entry, metric_entries
from app.semantics.execution import BINDINGS, receipts


STALE = "问数结果、口径版本或查看权限已变化，请重新问数并核对要修改的口径。"


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: str = Field(min_length=1, max_length=32)
    run_id: str = Field(min_length=1, max_length=32)


async def _verified(session: AsyncSession, answer: Answer):
    if deps.restricted() and not deps.user_can_chat():
        raise HTTPException(403, "请从有权查看的问数结果发起修改。")
    conversation, turn = await turn_access(session, answer.turn_id)
    job = await session.get(ChatTurnJob, turn.id)
    if (conversation.kind != "chat" or conversation.archived or turn.status != "done"
            or not job or job.status != "succeeded" or job.conversation_id != conversation.id
            or answer.run_id != job.run_id or turn_run_id(turn) != job.run_id):
        raise HTTPException(409, STALE)
    run = await session.get(Run, job.run_id)
    if (not run or run.status != "succeeded" or (run.origin or {}).get("turn_id") != job.id
            or not job.request.get(BINDINGS) or job.request[BINDINGS] != (run.options or {}).get(BINDINGS)):
        raise HTTPException(409, STALE)
    # A single day, a grouped result and an irregular period can all carry
    # verified bindings even when there are no adjacent periods to compare.
    proof = await attribution_scope.comparison(session, turn)
    if not proof or not proof.bindings or receipts(proof.bindings) != job.request[BINDINGS]:
        raise HTTPException(409, STALE)
    return proof.bindings


async def read(session: AsyncSession, answer: Answer) -> list[dict]:
    bindings = await _verified(session, answer)
    sources = list({item.metric.source_id for item in bindings.values()})
    current = await metric_entries(session, sources, keys=bindings.keys())
    by_ref = {entry.ref: entry for entry in current}
    if set(by_ref) != {item.definition_ref for item in bindings.values()}:
        raise HTTPException(409, STALE)
    return [await by_ref[item.definition_ref].detail(session) for item in bindings.values()]


async def origin(session: AsyncSession, answer: Answer, entry: Entry, *, commit: bool) -> dict:
    if commit:
        # Keep the referenced run stable against a retry until the audit event
        # is saved. The existing asset lock already serializes SQLite writes.
        await session.execute(select(ConversationTurn.id).where(ConversationTurn.id == answer.turn_id).with_for_update())
    bindings = await _verified(session, answer)
    if not entry.metric or entry.ref not in {item.definition_ref for item in bindings.values()}:
        raise HTTPException(409, STALE)
    return dict(**answer.model_dump(), ref=entry.ref, edition=entry.revision[1],
                revision_number=entry.publication.data["number"] if entry.publication else 0)


def summary(data: dict) -> dict:
    """A reviewer may read the proposal without access to the original conversation."""
    if source := data.get("answer_origin"):
        return {"answer_origin": {k: source[k] for k in ("edition", "revision_number")}}
    return {}
