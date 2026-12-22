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


class Resource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Text
    option: Literal["low", "high"]
    quantity: Count
    exclusive_group: Text | None = None


class Costs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit_price: str | None = Field(None, pattern=r"^[0-9]{1,10}(\.[0-9]{1,4})?$")
    currency: str | None = Field(None, pattern=r"^[A-Z]{3}$")
    basis: Text | None = None
    source: Text | None = None
    period: Text | None = None


class Compare(Revision):
    control_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    low: Count
    high: Count
    target: str = Field(pattern=r"^[0-9]{1,3}(\.[0-9]{1,6})?$")
    priority: Literal["quantity", "cost", "minimum_change", "undecided"]
    assumption: Text
    costs: Costs | None = None
    resources: list[Resource] = Field(default_factory=list, max_length=64)


@router.post("/checks/{run_id}/scenarios")
async def compare(run_id: str, payload: Compare, key: Key, session: AsyncSession = Depends(get_session)):
    return await scenarios.append(session, run_id, deps.current_principal(), key, payload, "sheet")


@router.get("/scenarios/{scenario_id}")
async def inspect_scenario(scenario_id: str, session: AsyncSession = Depends(get_session)):
    return await scenarios.read_sheet(session, scenario_id, deps.current_principal())


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Count
    choice: Literal["baseline", "supplement", "low", "high"]
    reason: Text


@router.post("/scenarios/{scenario_id}/decisions")
async def decide(scenario_id: str, payload: Decision, key: Key, session: AsyncSession = Depends(get_session)):
    from app.monitoring.scenario_decisions import choose

    return await choose(session, scenario_id, deps.current_principal(), payload, key)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: Count
    receipt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    action: Literal["approve", "reject"]
    note: Text


@router.post("/scenarios/{scenario_id}/decisions/{receipt_id}/actions")
async def review_decision(scenario_id: str, receipt_id: str, payload: Review, key: Key,
                          session: AsyncSession = Depends(get_session)):
    from app.monitoring.scenario_decisions import review

    return await review(session, scenario_id, receipt_id, deps.current_principal(), payload, key)
