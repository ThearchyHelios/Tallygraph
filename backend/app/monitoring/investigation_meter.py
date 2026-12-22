"""Atomically reserve before dispatch. No database transaction spans external I/O."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.data.request_budget import SourceRequestLimitExceeded, source_request_guard
from app.db import base
from app.db.base import utcnow
from app.db.models_investigation import Investigation as Job, InvestigationStep, Reservation

TOOLS = ("verify_metric", "verify_factors", "drill_dimension", "inspect_events", "inspect_counter_examples", "recommend_methods")


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    max_queries: int = Field(default=12, ge=1, le=12)
    max_source_requests: int = Field(default=12, ge=0, le=12)
    max_llm_calls: int = Field(default=0, ge=0, le=2)
    max_depth: int = Field(default=2, ge=0, le=2)
    max_hops: int = Field(default=1, ge=0, le=1)
    max_seconds: float = Field(default=60.0, ge=1, le=300)
    max_tools: int = Field(default=16, ge=1, le=16)


class Refused(RuntimeError):
    pass


class Meter:
    def __init__(self, job_id: str, token: str, *, clock=utcnow):
        self.job_id, self.token = job_id, token
        self.clock = clock

    def fence(self, now):
        return (Job.id == self.job_id, Job.state == "running", Job.token == self.token,
                Job.expires > now, Job.deadline > now)

    async def _reserve(self, stage, operation, sources, models, depth, hops):
        now = self.clock()
        async with base.SessionLocal() as db:
            job = await db.get(Job, self.job_id)
            if not job or now >= job.deadline or not job.expires or job.expires <= now:
                raise Refused("expired")
            limits = Limits.model_validate(job.limits)
            if depth > limits.max_depth or hops > limits.max_hops:
                raise Refused("budget_path")
            cap = min(limits.max_queries, limits.max_source_requests)
            admitted = await db.execute(
                update(Job).where(*self.fence(now), Job.queries + sources <= cap,
                                  Job.model_calls + models <= limits.max_llm_calls,
                                  Job.tools < limits.max_tools)
                .values(queries=Job.queries + sources, model_calls=Job.model_calls + models,
                        tools=Job.tools + 1).execution_options(synchronize_session=False)
            )
            if not admitted.rowcount:
                raise Refused("budget_or_lost_lease")
            row = Reservation(investigation_id=self.job_id, token=self.token, stage=stage, operation=operation,
                              depth=depth, hops=hops, source_cap=sources, models=models)
            db.add(row)
            try:
                await db.commit()
            except IntegrityError:
                raise Refused("duplicate_step") from None
            return row.id, min(job.expires, job.deadline)

    async def call(self, stage: str, operation: str, run: Callable[[], Awaitable[Any]], *,
                   sources: int = 0, model: bool = False, depth: int = 0, hops: int = 0,
                   authorize: Callable[[], Awaitable[None]] | None = None, ordinal: int | None = None):
        if (stage not in (("plan", "interpret") if model else (*TOOLS, "plan")) or min(sources, depth, hops) < 0
                or (model and sources) or not operation or len(operation) > 64):
            raise Refused("invalid_tool")
        depth = max(depth, int(stage == "drill_dimension"))
        hops = max(hops, int(stage in ("verify_factors", "inspect_events")))
        if authorize:
            await authorize()
        rid, deadline = await self._reserve(stage, operation, sources, int(model), depth, hops)
        count = invoked = 0
        state = "failed"
        result = None
        remaining = (deadline - self.clock()).total_seconds()
        stop = time.monotonic() + remaining
        denied = False

        def admit(debit: bool):
            nonlocal count, denied
            if denied or count >= sources or time.monotonic() >= stop:
                denied = True
                raise SourceRequestLimitExceeded("budget_dispatch")
            if debit:
                count += 1

        try:
            if remaining <= 0:
                raise Refused("expired")
            async with asyncio.timeout(remaining):
                if authorize:
                    await authorize()
                with source_request_guard(admit):
                    invoked = int(model)
                    result = await run()
                if denied:
                    raise Refused("budget_dispatch")
                if authorize:
                    await authorize()
            state = "sealed"
            return result
        except (SourceRequestLimitExceeded, TimeoutError) as exc:
            raise Refused("budget_dispatch" if denied else "expired") from exc
        finally:
            # Settle the exact debit and seal the step in one fenced transaction.
            # A crashed worker's reserved ceiling stays charged until inspected.
            now = self.clock()
            async with base.SessionLocal() as db:
                expired = now >= deadline
                changed = await db.execute(update(Job).where(
                    Job.id == self.job_id, Job.token == self.token, Job.state == "running"
                ).values(
                    queries=Job.queries - (sources - count), model_calls=Job.model_calls - (int(model) - invoked)))
                if not changed.rowcount:
                    # Only this attempt's audit survives losing the lease. Never refund, advance,
                    # or retain data from an operation whose authority is no longer current.
                    await db.execute(update(Reservation).where(
                        Reservation.id == rid, Reservation.token == self.token, Reservation.state == "reserved",
                    ).values(sources=count, models=invoked, finished=now, state="late_ignored"))
                    await db.commit()
                    raise Refused("lost_lease")
                await db.execute(update(Reservation).where(Reservation.id == rid).values(
                    sources=count, models=invoked, finished=now, state="expired" if expired else state))
                if expired:
                    await db.commit()
                    raise Refused("expired")
                if state == "sealed" and ordinal is not None:
                    db.add(InvestigationStep(investigation_id=self.job_id, reservation_id=rid,
                                             ordinal=ordinal, tool=stage, output=result))
                await db.commit()

    async def snapshot(self):
        async with base.SessionLocal() as db:
            job = await db.get(Job, self.job_id)
            rows = list(await db.scalars(select(Reservation).where(
                Reservation.investigation_id == self.job_id).order_by(Reservation.created_at, Reservation.id)))
            source_calls = sum(r.sources for r in rows)
            model_calls = sum(r.models for r in rows if r.state != "reserved")
            usage = {
                "queries": job.queries, "source_requests": source_calls,
                "pending_source_requests": max(0, job.queries - source_calls),
                "llm_calls": model_calls, "pending_llm_calls": max(0, job.model_calls - model_calls),
                "tool_calls": job.tools, "late_results": sum(r.state == "late_ignored" for r in rows),
                "depth": max((r.depth for r in rows), default=0), "hops": max((r.hops for r in rows), default=0),
            }
            attempts = [{
                "tool": r.stage, "state": r.state, "at": r.created_at, "finished": r.finished,
                "source_cap": r.source_cap, "source_requests": r.sources,
                "llm_calls": r.models if r.state != "reserved" else None, "depth": r.depth, "hops": r.hops,
            } for r in rows]
            return usage, attempts

    async def usage(self):
        return (await self.snapshot())[0]
