"""Authorized conditional worksheets for monitoring reports."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.db.base import get_session
from app.monitoring import scenarios
from app.monitoring.scenario_basis import MAX_COUNT


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/monitoring", tags=["monitoring"], dependencies=[Depends(no_store)])
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^\S+$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Count = Annotated[int, Field(ge=1, le=MAX_COUNT, strict=True)]


class ModelRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Text
    version: Text


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Count
    prior_revision: int = Field(ge=0, strict=True)
    model_ref: ModelRef
    basis: str = Field(pattern=r"^[0-9a-f]{64}$")
    valid_until: AwareDatetime


class Control(Revision):
    variable: Literal["increment"]
    unit: Literal["unit_count"]
    maximum: Count
    step: Count
    owner: Text
    source: Text


@router.get("/checks/{run_id}/scenarios")
async def workspace(run_id: str, session: AsyncSession = Depends(get_session)):
    return await scenarios.workspace(session, run_id, deps.current_principal())


@router.post("/checks/{run_id}/scenarios/control")
async def configure(run_id: str, payload: Control, key: Key, session: AsyncSession = Depends(get_session)):
    return await scenarios.append(session, run_id, deps.current_principal(), key, payload, "control")
