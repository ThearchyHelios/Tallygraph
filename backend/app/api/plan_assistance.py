"""Read-only interview. Accepting a suggestion is an explicit, revision-checked save."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal

from fastapi import Depends, HTTPException, UploadFile
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.base import get_session
from app.db.models_metrics import SemanticMetric
from app.memory.parsing import extract
from app.monitoring import plan_store as store
from app.monitoring.plan_assistant import assist
from app.monitoring.plan_feedback import trusted_reviews
from app.monitoring.plan_types import Key, PlanDocument, StrictInput
from app.monitoring.watch_access import source_access


class Turn(StrictInput):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class Interview(StrictInput):
    metric_key: Key
    definition_ref: Key | None = None
    mode: Literal["extract", "create", "revise", "feedback"]
    draft: PlanDocument
    message: str = Field(default="", max_length=2000)
    document: str = Field(default="", max_length=12000)
    history: list[Turn] = Field(default_factory=list, max_length=12)
    plan_id: str | None = Field(default=None, max_length=32)


async def document(file: UploadFile):
    store.owner()
    filename = Path(file.filename or "").name
    raw = await file.read(3_000_001)
    if len(raw) > 3_000_000 or Path(filename).suffix.lower() not in {".md", ".txt", ".docx"}:
        raise HTTPException(422, "请选择不超过 3 MB 的文本、Markdown 或 Word 文档。")
    try:
        text = (await asyncio.to_thread(extract, raw, filename, file.content_type or "", tables=True)).strip()
    except Exception:
        raise HTTPException(422, "文档无法读取，请检查格式或直接输入文字。") from None
    if not text or len(text) > 12000 or "\x00" in text:
        raise HTTPException(422, "请提供含有正文且不超过 12000 字的业务材料。")
    return {"text": text}


async def context(session, payload):
    metric, source = await store.metric_source(session, payload.metric_key, definition_ref=payload.definition_ref)
    revision = None
    reviews = []
    if payload.mode == "feedback" and not payload.plan_id:
        raise HTTPException(422, "请选择已保存的方案并记录反馈。")
    if payload.plan_id:
        plan, _ = await store.fetch(session, payload.plan_id)
        if plan.metric_id != metric.id:
            raise HTTPException(422, "请使用当前方案的指标。")
        revision = plan.revision
        if payload.mode == "feedback":
            reviews = await trusted_reviews(session, plan, metric, payload.draft.model_dump())
    selected = (metric.id, metric.version)
    rows = await session.scalars(store.available().where(
        SemanticMetric.source_id == metric.source_id,
        SemanticMetric.default_time_grain == metric.default_time_grain,
    ).order_by(SemanticMetric.key))
    display = await store.display_metrics(session, rows)
    root = display.get(payload.metric_key)
    if not root or (root.id, root.version) != selected:
        raise store.conflict()
    candidates = [store.describe(m) for m in display.values()]
    return (metric.id, revision, source_access(source, deps.current_principal()), store.describe(root), candidates, reviews)


async def interview(payload: Interview, session: AsyncSession = Depends(get_session)):
    before = await context(session, payload)
    await session.rollback()
    try:
        answer = await assist(session, mode=payload.mode, metric=before[3], catalog=before[4],
                              draft=payload.draft.model_dump(), message=payload.message,
                              document=payload.document, history=[h.model_dump() for h in payload.history], feedback=before[5])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None
    await session.rollback()
    if before != await context(session, payload):
        raise store.conflict()
    return answer
