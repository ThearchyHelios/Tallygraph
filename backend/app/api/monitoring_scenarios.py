"""Authorized conditional worksheets for monitoring reports."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.base import get_session
from app.monitoring import scenario_basis as basis


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring", tags=["monitoring"], dependencies=[Depends(no_store)])


@router.get("/checks/{run_id}/scenarios")
async def workspace(run_id: str, session: AsyncSession = Depends(get_session)):
    if not basis.enabled():
        return {"enabled": False}
    principal = deps.current_principal()
    card, gaps = await basis.read_basis(session, run_id, principal)
    return {"enabled": True, "state": "ready" if card else "unsupported", "baseline": card, "gaps": gaps}
