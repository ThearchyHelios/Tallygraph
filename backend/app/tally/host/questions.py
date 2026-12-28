"""Legacy discovery command. Return candidate releases only, never infer execution conditions."""
from __future__ import annotations

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.models_tally import TallyHead, TallyRelease

from ..contracts import Contract, Json, Member
from .access import audience, definition
from .active_learning import hints_enabled


class Question(Contract):
    text: str = Field(min_length=1, max_length=1000)
    release_id: Member | None = None
    source_ids: list[Member] = Field(default_factory=list, max_length=80)


async def resolve(s: AsyncSession, p: Principal, question: Question) -> Json:
    """Source and release constraints apply before the non-authoritative name ranking."""
    query = select(TallyRelease, TallyHead).join(TallyHead, TallyHead.release_id == TallyRelease.id)
    if question.release_id:
        query = query.where(TallyRelease.id == question.release_id)
    allowed = set(question.source_ids)
    options = []
    for row, head in await s.execute(query.order_by(TallyRelease.id)):
        d = definition(row)
        if head.paused or "explore" not in d.binding.uses or not audience(p, d):
            continue
        if allowed and not any(item["sources"] and set(item["sources"]) <= allowed
                               for item in row.manifest["contracts"]["paths"].values()):
            continue
        choice = dict(release_id=row.id, name=d.model.name, binding=d.binding.key,
                      space=row.space_id, version=row.version)
        rank = hints_enabled() and any(
            label and label.casefold() in question.text.casefold()
            for label in (d.model.object_id, d.model.name, *d.model.aliases)
        )
        options.append((rank, choice))
    options.sort(key=lambda option: not option[0])
    return dict(status="clarify", choices=[x for _, x in options[:100]],
                message="请在问数页选择口径并逐项确认原话、条件和执行范围。" if options else
                        "在当前授权和来源范围内未找到可用口径。")
