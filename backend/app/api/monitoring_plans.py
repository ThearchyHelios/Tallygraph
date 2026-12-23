"""Builder-owned, independently versioned analysis of enabled business metrics."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps, plan_assistance
from app.db.base import get_session
from app.db.models_plans import AttributionPlan
from app.monitoring import plan_store as store
from app.monitoring.plan_execution import trial
from app.monitoring.plan_types import CreatePlan, EditPlan, Trial
from app.monitoring.watch_access import source_access


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring/plans", tags=["monitoring"], dependencies=[Depends(no_store)])

router.include_router(plan_assistance.router)


@router.get("/catalog")
async def catalog(session: AsyncSession = Depends(get_session)):
    return await store.catalog(session)


@router.get("")
async def list_plans(session: AsyncSession = Depends(get_session)):
    return {"plans": await store.all_plans(session)}


@router.post("", status_code=201)
async def create(payload: CreatePlan, session: AsyncSession = Depends(get_session)):
    metric, source = await store.metric_source(session, payload.metric_key)
    plan = AttributionPlan(metric_key=metric.key, metric_id=metric.id, owner=store.owner(),
                           access=source_access(source, deps.current_principal()), draft=payload.draft.model_dump())
    session.add(plan)
    await session.flush()
    session.add(store.revision(plan, "create"))
    await session.commit()
    return await store.detail(session, plan.id)


@router.get("/{plan_id}")
async def read(plan_id: str, session: AsyncSession = Depends(get_session)):
    return await store.detail(session, plan_id)


@router.put("/{plan_id}")
async def edit(plan_id: str, payload: EditPlan, session: AsyncSession = Depends(get_session)):
    plan, _ = await store.fetch(session, plan_id, payload.expected_revision)
    await store.change(session, plan, payload.expected_revision, "edit", draft=payload.draft.model_dump())
    await session.commit()
    return await store.detail(session, plan_id)


@router.post("/{plan_id}/trial")
async def run_trial(plan_id: str, payload: Trial, session: AsyncSession = Depends(get_session)):
    return await trial(session, plan_id, payload)
