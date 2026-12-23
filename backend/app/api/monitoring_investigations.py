"""Investigation actions are owner-scoped and reauthorize every response."""
from __future__ import annotations

from typing import Annotated
from fastapi import APIRouter, BackgroundTasks, Depends, Header, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.base import get_session
from app.db.models_investigation import Investigation
from app.monitoring import investigations as service


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring", tags=["monitoring"], dependencies=[Depends(no_store)])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^\S+$")]
Session = Annotated[AsyncSession, Depends(get_session)]


@router.post("/checks/{run_id}/investigations", status_code=202)
async def create(run_id: str, body: service.Start, key: Key, session: Session, background: BackgroundTasks):
    principal = deps.current_principal()
    job, new = await service.create(session, principal, run_id, body, key)
    if new and not job.context["manual"]:
        background.add_task(service.run, job.id)
    return await service.view(session, job, principal)


@router.get("/checks/{run_id}/investigations")
async def latest(run_id: str, session: Session):
    if not service.enabled():
        return {"enabled": False}
    principal = deps.current_principal()
    actor = service.actor(principal)
    job = await session.scalar(select(Investigation).where(Investigation.run_id == run_id,
        Investigation.actor_ref == actor).order_by(Investigation.created_at.desc()).limit(1))
    if not job:
        report, _ = await service.resolve_report(session, run_id=run_id, principal=principal, current=True)
        return {"enabled": report.get("evidence_status") == "verified", "item": None}
    return {"enabled": True, "item": await service.view(session, job, principal)}


@router.get("/investigations/{job_id}")
async def get(job_id: str, session: Session):
    return await service.view(session, await session.get(Investigation, job_id), deps.current_principal())


@router.post("/investigations/{job_id}/actions")
async def act(job_id: str, body: service.Action, key: Key, session: Session, background: BackgroundTasks):
    principal = deps.current_principal()
    job = await session.get(Investigation, job_id)
    changed = await service.act(session, job, principal, body, key)
    if changed:
        if body.action == "advance":
            background.add_task(service.process, job.id, job.token)
        elif body.action == "resume" and not job.context["manual"]:
            background.add_task(service.run, job.id)
    return await service.view(session, job, principal)
