"""Business review and reusable methods. No caller-supplied identity, scope or evidence path."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.base import get_session
from app.monitoring import cases


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring", tags=["monitoring"], dependencies=[Depends(no_store)])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^\S+$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class LocalDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=160)
    kind: Literal["standard", "report", "review"]
    text: str = Field(min_length=1, max_length=64000)


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: LocalDocument
    code: Text
    line: int = Field(gt=0)
    question: Text | None = None
    confirmed: Literal[True]
    metric_impact: Literal["unchanged", "recheck", "new_version"]


class FieldReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expected_revision: int = Field(gt=0, strict=True)
    run_id: str = Field(min_length=1, max_length=32)
    report_revision: int = Field(gt=0, strict=True)
    verdict: Literal["confirmed", "additional", "rejected", "invalid_data", "uncertain"]
    reason_codes: list[Text] = Field(max_length=4)
    impact: Text = "用于安排核查顺序，实际效果待复核"
    basis: Text
    method: Text
    conditions: Text
    differences: Text
    counterexample: Text
    valid_until: AwareDatetime
    citation: Citation | None = None


@router.get("/cases")
async def queue(session: AsyncSession = Depends(get_session)):
    return await cases.queue(session, deps.current_principal())


@router.post("/incidents/{incident_id}/cases")
async def review(incident_id: str, payload: FieldReview, key: Key, session: AsyncSession = Depends(get_session)):
    return await cases.create_draft(session, deps.current_principal(), incident_id, payload, key)


@router.post("/incidents/{incident_id}/case-candidates")
async def suggest(incident_id: str, payload: LocalDocument, session: AsyncSession = Depends(get_session)):
    if not cases.enabled():
        raise cases.invisible()
    await cases.resolve_source(session, incident_id, deps.current_principal())
    return await cases.propose_questions(session, payload)


class CaseAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(gt=0, strict=True)
    action: Literal["submit", "approve", "reject", "retire", "revise", "restore"]
    method: Text | None = None
    impact: Text | None = None
    decision: Text


@router.post("/cases/{case_id}/actions")
async def case_action(case_id: str, payload: CaseAction, key: Key, session: AsyncSession = Depends(get_session)):
    from app.monitoring.case_publication import transition

    return await transition(session, deps.current_principal(), case_id, payload, key)


@router.get("/cases/recommendations/{run_id}")
async def recommendations(run_id: str, session: AsyncSession = Depends(get_session)):
    from app.db.base import utcnow
    from app.monitoring.case_search import recommend_methods

    items = await recommend_methods(session, run_id=run_id, principal=deps.current_principal(), as_of=utcnow())
    return {"items": items}


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=32)
    expected_revision: int = Field(gt=0, strict=True)
    rating: Literal["helpful", "unhelpful", "misleading"]
    decision: Text


@router.post("/cases/{case_id}/feedback")
async def feedback(case_id: str, payload: Feedback, key: Key, session: AsyncSession = Depends(get_session)):
    from app.monitoring.case_publication import feedback as record

    return await record(session, deps.current_principal(), case_id, payload, key)
