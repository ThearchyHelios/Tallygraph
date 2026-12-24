"""Count executor dispatches independently of reservations and tool results."""
from datetime import timedelta
import asyncio

import pytest

from app.data.request_budget import reserve_source_request
from app.db.base import utcnow
from app.db.models_investigation import Investigation
from app.monitoring.investigation_meter import Limits, Meter, Refused
from tests.appdb import isolated_sqlite_app_db
from tests.test_watch_context import watch_source  # noqa: F401


async def account(session, **limits):
    now = utcnow()
    row = Investigation(run_id="r", actor_ref="local", context={}, request_key="i", digest="a",
                        limits=Limits(**limits).model_dump(), state="running", token="t", expires=now+timedelta(minutes=1),
                        deadline=now+timedelta(minutes=1))
    session.add(row)
    await session.commit()
    return row.id


@pytest.mark.asyncio
@pytest.mark.parametrize("queries", [1, 2, 4, 12])
@pytest.mark.parametrize("models", [0, 1, 2])
async def test_meter_counts_dispatches_even_on_limits(tmp_path, queries, models):
    async with isolated_sqlite_app_db(tmp_path) as session:
        rid = await account(session, max_queries=queries, max_llm_calls=models)
        seen, calls = [], []
        meter = Meter(rid, "t")

        async def model():
            calls.append("called")

        for i in range(models):
            await meter.call("plan", str(i), model, model=True)
        with pytest.raises(Refused, match="budget"):
            await meter.call("plan", "extra", model, model=True)
        assert len(calls) == models

        async def query():
            reserve_source_request()
            seen.append(1)

        for i in range(queries):
            await meter.call("verify_metric", f"read{i}", query, sources=1)
        with pytest.raises(Refused, match="budget"):
            await meter.call("verify_metric", "extra_read", query, sources=1)
        usage = await meter.usage()
        assert usage["source_requests"] == usage["queries"] == len(seen) == queries
        assert usage["llm_calls"] == models


@pytest.mark.asyncio
async def test_cross_session_admission_last_slot_duplicate_and_timeout(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        rid = await account(session, max_queries=1, max_seconds=1)
        seen = []

        async def attempt(key):
            async def operation():
                reserve_source_request()
                seen.append(key)
                await asyncio.sleep(0.04)
            try:
                await Meter(rid, "t").call("verify_metric", key, operation, sources=1)
            except Refused:
                pass
        await asyncio.gather(*(attempt(str(i)) for i in range(5)))
        assert len(seen) == 1
        await attempt(seen[0])
        assert len(seen) == 1
        with pytest.raises(Refused, match="expired"):
            await Meter(rid, "t", clock=lambda: utcnow()+timedelta(minutes=2)).call("plan", "late", lambda: None, model=True)


@pytest.mark.asyncio
async def test_raw_attempts_count_once_and_permissions_are_checked(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        rid = await account(session, max_queries=2, max_depth=0, max_hops=0)
        seen = []
        meter = Meter(rid, "t")

        async def repeated():
            for _ in range(2):
                reserve_source_request()
                seen.append(1)
        for denied in ({"depth": 1}, {"hops": 1}):
            with pytest.raises(Refused):
                await meter.call("drill_dimension", "denied", repeated, sources=1, **denied)
        with pytest.raises(Refused):
            await meter.call("free_sql", "invalid", repeated, sources=1)
        with pytest.raises(Refused):
            await meter.call("verify_metric", "probe", repeated, sources=1)
        with pytest.raises(Refused):
            await meter.call("verify_metric", "probe", repeated, sources=1)
        assert seen == [1]
        assert (await meter.usage())["source_requests"] == 1


@pytest.mark.asyncio
async def test_source_executor_and_permission_loss_before_dispatch(watch_source):
    from sqlalchemy import event
    from app.data.engine import engines
    from app.db.models import DataSource
    from app.monitoring.replay import fetch_metric_series
    from app.semantics.execution import AccessDenied, live_metrics

    session, _, sid, key = watch_source
    rid = await account(session, max_queries=4)
    engine = await engines.get(await session.get(DataSource, sid))
    observed = []

    def count(*args):
        observed.append("source")

    async def query():
        async with SessionLocal() as db:
            bound = (await live_metrics(db, [key], permitted_source_ids={sid}))[key]
            return await fetch_metric_series(metric=bound.metric, source=bound.source,
                                             scope={"factory_code": "F01", "line_code": "L01"},
                                             grain="day", date_from="2026-11-23", date_to="2026-11-30", entities=[])

    checks = []

    async def revoked():
        checks.append(1)
        if len(checks) > 1:
            raise PermissionError()

    from app.db.base import SessionLocal

    meter = Meter(rid, "t")
    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        with pytest.raises(PermissionError):
            await meter.call("verify_metric", "revoked", query, sources=2, authorize=revoked)
        async with SessionLocal() as db:
            with pytest.raises(AccessDenied):
                await live_metrics(db, [key], permitted_source_ids=set())
        assert not observed
        await meter.call("verify_metric", "allowed", query, sources=2)
        assert (await meter.usage())["source_requests"] == len(observed) == 1
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)


@pytest.mark.asyncio
async def test_deadline_charges_dispatch_and_forbids_final_interpretation(tmp_path):
    async with isolated_sqlite_app_db(tmp_path) as session:
        rid = await account(session, max_queries=4, max_llm_calls=1)
        t = [utcnow()]
        meter = Meter(rid, "t", clock=lambda: t[0])
        calls = []

        async def slow():
            reserve_source_request()
            calls.append("read")
            t[0] += timedelta(minutes=2)

        with pytest.raises(Refused, match="expired"):
            await meter.call("verify_metric", "slow", slow, sources=3)
        with pytest.raises(Refused, match="expired"):
            await meter.call("interpret", "forbidden", slow, model=True)
        usage = await meter.usage()
        assert calls == ["read"] and usage["queries"] == usage["source_requests"] == 1
        assert usage["llm_calls"] == 0 and usage["pending_source_requests"] == 0


@pytest.mark.asyncio
async def test_inner_diagnosis_cannot_replace_outer_admission(tmp_path):
    from app.monitoring.budget import DiagnosisLedger, InvestigationBudget

    async with isolated_sqlite_app_db(tmp_path) as session:
        rid = await account(session, max_queries=1)
        nested = DiagnosisLedger(InvestigationBudget(max_queries=12))

        async def op():
            reserve_source_request()
            reserve_source_request()

        with pytest.raises(Refused):
            await Meter(rid, "t").call("verify_metric", "nested", lambda: nested.run("nested", op), sources=1)
        assert nested.queries_used == 1
