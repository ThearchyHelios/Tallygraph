"""Builder-owned, independently versioned analysis of enabled business metrics."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps, plan_assistance
from app.db.base import get_session
from app.db.models_plans import AttributionPlan
from app.monitoring import plan_store as store
from app.monitoring.plan_execution import trial
from app.monitoring.plan_feedback import Feedback, record
from app.monitoring.plan_impact import impact
from app.monitoring.plan_types import Binding, CreatePlan, EditPlan, Publish, Rollback, Trial
from app.monitoring.plan_versions import bind, release_plan, report_plans
from app.monitoring.watch_access import source_access


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring/plans", tags=["monitoring"], dependencies=[Depends(no_store)])

# The access-key gate matches the original route template, including the plans prefix.
router.add_api_route("/document", plan_assistance.document, methods=["POST"])
router.add_api_route("/assist", plan_assistance.interview, methods=["POST"])


@router.get("/catalog")
async def catalog(session: AsyncSession = Depends(get_session)):
    return await store.catalog(session)


@router.get("")
async def list_plans(session: AsyncSession = Depends(get_session)):
    return {"plans": await store.all_plans(session)}


@router.post("", status_code=201)
async def create(payload: CreatePlan, session: AsyncSession = Depends(get_session)):
    metric, source = await store.metric_source(session, payload.metric_key, definition_ref=payload.definition_ref)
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
    plan, _ = await store.fetch(session, plan_id, payload.expected_revision, definition_ref=payload.definition_ref)
    await store.change(session, plan, payload.expected_revision, "edit", draft=payload.draft.model_dump())
    await session.commit()
    return await store.detail(session, plan_id)


@router.post("/{plan_id}/trial")
async def run_trial(plan_id: str, payload: Trial, session: AsyncSession = Depends(get_session)):
    return await trial(session, plan_id, payload)


@router.post("/{plan_id}/publish")
async def publish(plan_id: str, payload: Publish, session: AsyncSession = Depends(get_session)):
    return await release_plan(session, plan_id, payload)


@router.post("/{plan_id}/rollback")
async def rollback(plan_id: str, payload: Rollback, session: AsyncSession = Depends(get_session)):
    return await release_plan(session, plan_id, payload, rollback=True)


@router.post("/{plan_id}/bind")
async def associate(plan_id: str, payload: Binding, session: AsyncSession = Depends(get_session)):
    return await bind(session, plan_id, payload)


@router.get("/by-report/{run_id}")
async def linked(run_id: str, session: AsyncSession = Depends(get_session)):
    return await report_plans(session, run_id)


@router.post("/{plan_id}/impact")
async def preview(plan_id: str, payload: EditPlan, session: AsyncSession = Depends(get_session)):
    return await impact(session, plan_id, payload)


@router.post("/{plan_id}/feedback")
async def give_feedback(plan_id: str, payload: Feedback, session: AsyncSession = Depends(get_session)):
    return await record(session, plan_id, payload)
