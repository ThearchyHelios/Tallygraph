"""The Phase 4 three-engine fixture powers the Phase 5 application ledger tests."""

from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from app.api.deps import Principal
from app.cluster import mutex
from app.data import engine, tally_readonly
from app.db import base
from app.db.base import Base
from app.db.models_identity import Group, GroupMember, User
from app.db.models_tally_v5 import TallyAuditEvent, TallyPlatformJob, TallyTenantPolicy
from app.tally.contracts import Refusal, digest
from app.tally.host import platform_v5 as host
from app.tally.host.platform_v5 import SqlTenantPlatformService, verify_platform_receipts_offline
from app.tally.v2_contracts import (
    AuditMetricEvent,
    IdempotentJobReceipt,
    TenantPlatformService,
    seal_audit_event,
    seal_job_receipt,
    seal_tenant_policy,
)
from sqlalchemy import event as sql_event
from sqlalchemy import select, update
from sqlalchemy import text as sql_text
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema
from test_tally_p2_tse_temporal_multifact import db as db  # noqa: PLC0414 - shared three-engine fixture

NOW = datetime(2026, 5, 3, 23, 59, 59, 950000, tzinfo=UTC)
NEXT = NOW + timedelta(milliseconds=50)
SCOPE = {"tenant_id": "TenantA", "space_id": "Workspace"}
QUOTA = {**SCOPE, "actor_id": "actor", "source_ids": ["source"], "now": NOW}
RESERVE = {**QUOTA, "kind": "query", "idempotency_key": "Key", "request_digest": digest(["query"])}
_TABLES = [
    model.__table__ for model in (TallyTenantPolicy, TallyPlatformJob, TallyAuditEvent, User, Group, GroupMember)
]


@pytest.fixture
async def sessions(db):
    """Reuse TALLY_P2_{POSTGRES,MYSQL}_URL. Never drop an existing application table."""
    engine = db.engine
    schema = None
    if db.dialect != "sqlite":
        schema = "tg_" + uuid4().hex[:16]
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
        engine = engine.execution_options(schema_translate_map={None: schema})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=_TABLES, checkfirst=False)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        if schema:
            async with db.engine.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=db.dialect == "postgres"))


@pytest.fixture
async def service(sessions):
    async with sessions() as session:
        yield SqlTenantPlatformService(session)


def _policy(**changes):
    return seal_tenant_policy(**({
        **SCOPE, "allowed_actor_ids": ["actor"], "allowed_source_ids": ["source"],
        "max_concurrent_jobs": 2, "max_daily_queries": 3, "max_rows_per_query": 12,
        "max_model_calls_per_day": 4,
    } | changes))


def _event(**metadata):
    return seal_audit_event(**SCOPE, event_id="event_a", actor_id="actor", surface="gateway_mcp_a2a",
                            category="quota", action="check_quota", outcome="allowed", recorded_at=NOW,
                            metadata=metadata)


@contextmanager
def _refused(code, status=409):
    with pytest.raises(Refusal) as caught:
        yield
    assert (caught.value.code, caught.value.status) == (code, status)


async def test_policy_revisions_validation_and_audit(service):
    assert isinstance(service, TenantPlatformService)
    assert await service.get_policy(**SCOPE) is None
    with _refused("unknown_tenant_policy", 404):
        await service.check_quota(**QUOTA)
    with _refused("policy_revision_conflict"):
        await service.upsert_policy(_policy(revision=2))
    policy = _policy()
    for change in ({"allow_cross_tenant_read": True}, {"allow_cross_tenant_template_share": True},
                   {"policy_digest": "0" * 64}):
        with _refused("policy_corrupt"):
            await service.upsert_policy(policy.model_copy(update=change))
    assert await service.upsert_policy(policy) == policy
    for revision in (1, 3):
        with _refused("policy_revision_conflict"):
            await service.upsert_policy(_policy(revision=revision))
    revised = _policy(revision=2, max_concurrent_jobs=1)
    assert await service.upsert_policy(revised) == revised
    assert await service.get_policy(**SCOPE) == revised
    assert await service.list_policies(**SCOPE) == [revised]
    events = await service.list_audit_events(**SCOPE)
    assert len(events) == 2
    assert all((e.category, e.action, e.outcome) == ("quota", "upsert_policy", "succeeded") for e in events)
    assert {e.metadata["revision"] for e in events} == {1, 2}


async def test_case_exact_tenant_space_and_key_isolation(service, sessions):
    scopes = [SCOPE, SCOPE | {"tenant_id": "tenanta"}, SCOPE | {"space_id": "workspace"}]
    jobs = []
    for index, scope in enumerate(scopes):
        policy = _policy(**scope, max_concurrent_jobs=index + 1)
        await service.upsert_policy(policy)
        assert await service.get_policy(**scope) == policy
        assert (await service.check_quota(**(QUOTA | scope))).usage.active_jobs == 0
        jobs.append(await service.reserve_job(**(RESERVE | scope), requested_model_calls=index))
    await service.session.commit()

    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert len(await ledger.list_policies()) == len({j.job_id for j in jobs}) == 3
        assert len(await ledger.list_policies(tenant_id="TenantA")) == 2
        assert len(await ledger.list_policies(space_id="Workspace")) == 2
        for index, scope in enumerate(scopes):
            assert await ledger.list_policies(**scope) == [_policy(**scope, max_concurrent_jobs=index + 1)]
            assert await ledger.list_jobs(**scope) == [jobs[index]]
            quota = await ledger.check_quota(**(QUOTA | scope))
            usage = quota.usage
            assert (usage.active_jobs, usage.daily_queries_used, usage.daily_model_calls_used) == (1, 1, index)
            assert quota.allowed == (index != 0)
            events = await ledger.list_audit_events(**scope)
            assert len(events) == 5
            assert all(e.tenant_id == scope["tenant_id"] and e.space_id == scope["space_id"] for e in events)
            assert [e.metadata["job_id"] for e in events if e.category == "job"] == [jobs[index].job_id]
            other = jobs[(index + 1) % 3].job_id
            with _refused("unknown_job", 404):
                await ledger.get_job(**scope, job_id=other)
            with _refused("unknown_job", 404):
                await ledger.cancel_job(**scope, job_id=other, reason="stop")
        for change in ({"idempotency_key": "key"}, {"kind": "analysis"}):
            distinct = await ledger.reserve_job(**(RESERVE | scopes[2] | change))
            assert not distinct.deduplicated and distinct.job_id != jobs[2].job_id


@pytest.mark.parametrize(("limits", "request_changes", "denied"), [
    ({"allowed_actor_ids": []}, {}, "actor_not_allowed"),
    ({}, {"actor_id": "Actor"}, "actor_not_allowed"),
    ({"allowed_source_ids": []}, {}, "source_not_allowed"),
    ({}, {"source_ids": ["source", "Source"]}, "source_not_allowed"),
    ({}, {"requested_rows": 13}, "max_rows_per_query"),
    ({"max_model_calls_per_day": 0}, {"requested_model_calls": 1}, "max_model_calls_per_day"),
    ({"max_daily_queries": 1}, {}, "max_daily_queries"),
    ({"max_concurrent_jobs": 1}, {}, "max_concurrent_jobs"),
])
async def test_each_limit_denies_admission_and_emits_only_refusal(service, limits, request_changes, denied):
    await service.upsert_policy(_policy(**limits))
    if denied in ("max_daily_queries", "max_concurrent_jobs"):
        await service.reserve_job(**(RESERVE | {"idempotency_key": "first"}))
    before = await service.list_jobs(**SCOPE)
    decision = await service.check_quota(**(QUOTA | request_changes))
    assert not decision.allowed and decision.violated_limits == [denied]
    is_limit = denied.startswith("max_")
    with _refused(denied, 429 if is_limit else 403):
        await service.reserve_job(**(RESERVE | request_changes))
    assert service.session.in_transaction()
    assert await service.list_jobs(**SCOPE) == before
    events = [e for e in await service.list_audit_events(**SCOPE) if e.outcome == "refused"]
    assert len(events) == 2
    assert all(e.category == ("quota" if is_limit else "access_denied") and e.refusal_code == denied for e in events)


async def test_all_violations_ordered_and_negative_requests_rejected(service):
    policy = await service.upsert_policy(_policy(max_concurrent_jobs=1, max_daily_queries=1))
    for field in ("requested_rows", "requested_model_calls"):
        with _refused("invalid_quota_request", 422):
            await service.check_quota(**QUOTA, **{field: -1})
        with _refused("invalid_quota_request", 422):
            await service.reserve_job(**RESERVE, **{field: -1})
    cross = await service.check_quota(**QUOTA, caller_tenant_id="tenanta")
    assert cross.violated_limits == ["cross_tenant_denied"]
    assert (await service.check_quota(**QUOTA, caller_tenant_id="TenantA")).allowed
    await service.reserve_job(**RESERVE, requested_rows=12, requested_model_calls=4)
    decision = await service.check_quota(**(QUOTA | {
        "caller_tenant_id": "tenanta", "actor_id": "other", "source_ids": ["blocked"],
        "requested_rows": 13, "requested_model_calls": 1,
    }))
    assert not decision.allowed and decision.policy_digest == policy.policy_digest
    assert decision.violated_limits == [
        "cross_tenant_denied", "actor_not_allowed", "source_not_allowed", "max_concurrent_jobs",
        "max_daily_queries", "max_rows_per_query", "max_model_calls_per_day",
    ]
    denied = [e for e in await service.list_audit_events(**SCOPE) if e.outcome == "refused"]
    assert len(denied) == 2
    assert all(e.category == "access_denied" and e.refusal_code == "cross_tenant_denied" for e in denied)


async def test_noncanonical_lookup_keys_never_alias_a_valid_scope_or_job(service):
    await service.upsert_policy(_policy())
    job = await service.reserve_job(**RESERVE)
    for change in ({"tenant_id": "TenantA "}, {"space_id": "Workspace "}):
        invalid = SCOPE | change
        with _refused("invalid_scope", 422):
            await service.get_policy(**invalid)
        with _refused("invalid_scope", 422):
            await service.list_policies(**invalid)
        with _refused("invalid_scope", 422):
            await service.list_audit_events(**invalid)
        with _refused("invalid_scope", 422):
            await service.list_jobs(**invalid)
    for change in ({"kind": "query "}, {"idempotency_key": "Key "}):
        with _refused("invalid_job_request", 422):
            await service.reserve_job(**(RESERVE | change))
    with _refused("unknown_job", 404):
        await service.get_job(**SCOPE, job_id=job.job_id + " ")


async def test_single_charge_across_retries_commit_and_utc_rollover(service, sessions):
    await service.upsert_policy(_policy(max_concurrent_jobs=1))
    offset = timezone(timedelta(hours=8))
    queued = await service.reserve_job(**(RESERVE | {"now": NOW.astimezone(offset)}), requested_model_calls=2)
    assert queued.state == "queued" and not queued.deduplicated
    key = {**SCOPE, "job_id": queued.job_id}
    running = await service.start_job(**key, now=NOW)
    assert running.state == "running"
    with _refused("job_state_conflict"):
        await service.start_job(**key, now=NOW)
    await service.session.commit()

    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        retry = await ledger.reserve_job(**RESERVE, requested_model_calls=2)
        assert retry == seal_job_receipt(**(running.wire() | {"deduplicated": True}))
        assert await ledger.get_job(**key) == running
        with _refused("idempotency_conflict"):
            await ledger.reserve_job(**(RESERVE | {"request_digest": digest(["different"])}))
        assert session.in_transaction()
        today = (await ledger.check_quota(**(QUOTA | {"now": NOW.astimezone(offset)}))).usage
        assert (today.day_utc, today.daily_queries_used, today.daily_model_calls_used) == ("2026-05-03", 1, 2)
        tomorrow = (await ledger.check_quota(**(QUOTA | {"now": NEXT}))).usage
        assert (tomorrow.day_utc, tomorrow.active_jobs) == ("2026-05-04", 1)
        assert tomorrow.daily_queries_used == tomorrow.daily_model_calls_used == 0
        finished = await ledger.complete_job(**key, result_record_id="record", now=NEXT,
                                             queries_charged=2, rows_charged=7, model_calls_charged=3)
        assert (finished.state, finished.result_record_id) == ("succeeded", "record")
        await session.commit()

    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert await ledger.list_jobs(**SCOPE) == [finished]
        assert await ledger.reserve_job(**RESERVE) == seal_job_receipt(**(finished.wire() | {"deduplicated": True}))
        usage = (await ledger.check_quota(**QUOTA)).usage
        assert (usage.active_jobs, usage.daily_queries_used, usage.daily_model_calls_used) == (0, 2, 3)
        assert (await ledger.check_quota(**(QUOTA | {"now": NEXT}))).usage.daily_queries_used == 0
        events = [e for e in await ledger.list_audit_events(**SCOPE) if e.category == "job"]
        assert sorted(e.action for e in events) == ["complete_job", "reserve_job", "start_job"]
        assert (sum(e.queries_count for e in events), sum(e.rows_count for e in events),
                sum(e.model_calls_count for e in events)) == (2, 7, 3)


@pytest.mark.parametrize("running", [False, True])
async def test_cancel_releases_slot_and_preserves_first_reason(service, sessions, running):
    await service.upsert_policy(_policy(max_concurrent_jobs=1, max_daily_queries=1))
    queued = await service.reserve_job(**RESERVE, requested_model_calls=4)
    key = {**SCOPE, "job_id": queued.job_id}
    if running:
        await service.start_job(**key, now=NOW)
    assert not (await service.check_quota(**QUOTA)).allowed
    cancelled = await service.cancel_job(**key, reason="stop", now=NOW)
    assert (cancelled.state, cancelled.cancelled_at, cancelled.cancel_reason) == ("cancelled", NOW, "stop")
    assert (await service.check_quota(**QUOTA, requested_model_calls=4)).allowed
    await service.session.commit()
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert cancelled == await ledger.get_job(**key)
        assert cancelled == await ledger.cancel_job(**key, reason="replacement", now=NEXT)
        with _refused("job_state_conflict"):
            await ledger.complete_job(**key, result_record_id="late", now=NEXT)
        with _refused("job_state_conflict"):
            await ledger.fail_job(**key, failure_code="late", now=NEXT)
        assert (await ledger.reserve_job(**RESERVE)).deduplicated
        assert (await ledger.reserve_job(**(RESERVE | {"idempotency_key": "new"}))).state == "queued"
        events = [e for e in await ledger.list_audit_events(**SCOPE) if e.action == "cancel_job"]
        assert len(events) == 1 and events[0].outcome == "cancelled"


@pytest.mark.parametrize("final", ["failed", "succeeded"])
async def test_terminal_result_and_failure_are_immutable(service, final):
    await service.upsert_policy(_policy())
    job = await service.reserve_job(**RESERVE)
    key = dict(**SCOPE, job_id=job.job_id, now=NOW)
    with _refused("invalid_job_request", 422):
        await service.fail_job(**key, failure_code="")
    with _refused("invalid_job_request", 422):
        await service.complete_job(**key, result_record_id="")
    with _refused("invalid_job_request", 422):
        await service.complete_job(**key, result_record_id="record", rows_charged=-1)
    with _refused("invalid_job_request", 422):
        await service.cancel_job(**key, reason="")
    for limit, charges in (("max_daily_queries", {"queries_charged": 4}),
                           ("max_model_calls_per_day", {"model_calls_charged": 5}),
                           ("max_rows_per_query", {"rows_charged": 13})):
        with _refused(limit, 429):
            await service.complete_job(**key, result_record_id="record", **charges)
    assert await service.get_job(**SCOPE, job_id=job.job_id) == job
    if final == "failed":
        ended = await service.fail_job(**key, failure_code="timeout")
        assert ended.failure_code == "timeout"
    else:
        ended = await service.complete_job(**key, result_record_id="record")
        assert ended.result_record_id == "record"
    assert ended.state == final
    for call, params in ((service.start_job, {}), (service.cancel_job, {"reason": "late"}),
                         (service.fail_job, {"failure_code": "late"}),
                         (service.complete_job, {"result_record_id": "late"})):
        with _refused("job_state_conflict"):
            await call(**key, **params)
    assert await service.get_job(**SCOPE, job_id=job.job_id) == ended


@pytest.mark.parametrize(("limits", "keys", "code"), [
    (None, ["same"] * 2, None),  # An unmanaged ledger has no policy row to lock.
    (None, ["same"] * 8, None),  # Multiple losers hold shared locks after unique-key conflicts.
    ({"max_concurrent_jobs": 1}, ["same"] * 2, None),
    ({"max_concurrent_jobs": 1}, ["first", "other"], "max_concurrent_jobs"),
    ({"max_daily_queries": 1}, ["first", "other"], "max_daily_queries"),
    ({"max_model_calls_per_day": 1}, ["first", "other"], "max_model_calls_per_day"),
])
async def test_racing_reservations_share_one_admission(sessions, limits, keys, code):
    if limits:
        async with sessions.begin() as session:
            await SqlTenantPlatformService(session).upsert_policy(_policy(**limits))

    # All transactions must observe a miss before any can proceed.
    barrier = asyncio.Barrier(len(keys))

    async def reserve(key):
        async with sessions.begin() as session:
            ledger = SqlTenantPlatformService(session)
            assert await ledger.list_jobs(**SCOPE) == []
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                return await ledger.reserve_job(
                    **(RESERVE | {"idempotency_key": key}), requested_model_calls=1,
                )
            except Refusal as exc:
                assert exc.status == 429
                return exc.code

    results = await asyncio.gather(*(reserve(key) for key in keys), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    receipts = [r for r in results if isinstance(r, IdempotentJobReceipt)]
    if code:
        assert len(receipts) == 1 and code in results
    else:
        assert len({r.job_id for r in receipts}) == 1
        assert sorted(r.deduplicated for r in receipts) == [False] + [True] * (len(keys) - 1)
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        jobs = await ledger.list_jobs(**SCOPE)
        assert len(jobs) == 1 and not jobs[0].deduplicated
        assert jobs[0].queries_charged == jobs[0].model_calls_charged == 1
        assert len([e for e in await ledger.list_audit_events(**SCOPE) if e.action == "reserve_job"]) == 1


@pytest.mark.parametrize("use_host", [False, True], ids=["service", "host"])
async def test_retries_validate_inputs_and_current_grants_before_replay(sessions, monkeypatch, use_host):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    actor = Principal(username="actor", user_id="actor", role="user", verified=True, mode="local", via="session")
    request = {**RESERVE, "requested_model_calls": 4}
    async with sessions.begin() as session:
        session.add(User(id=actor.user_id, username=actor.username, role=actor.role))
        ledger = SqlTenantPlatformService(session)
        await ledger.upsert_policy(_policy(max_concurrent_jobs=1, max_daily_queries=1))
        job = await ledger.reserve_job(**request)

    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)

        async def replay(**changes):
            data = request | changes
            if use_host:
                del data["now"]
                return IdempotentJobReceipt.model_validate(await host.reserve_platform_job(session, actor, data))
            return await ledger.reserve_job(**data)

        # An invalid retry must never touch a receipt, even if the original key and digest are correct.
        with monkeypatch.context() as patch:
            patch.setattr(SqlTenantPlatformService, "_job", Mock(side_effect=AssertionError("premature lookup")))
            for field in ("requested_rows", "requested_model_calls"):
                with _refused("invalid_quota_request", 422):
                    await replay(**{field: -1})
            for sources in ([""], ["source "], ["x" * 65], ["source\x00"]):
                with _refused("invalid_quota_request", 422):
                    await replay(source_ids=sources)

        retry = await replay(caller_tenant_id="TenantA")
        assert retry.job_id == job.job_id and retry.deduplicated
        with _refused("cross_tenant_denied", 403):
            await replay(caller_tenant_id="tenanta")
        with _refused("source_not_allowed", 403):
            await replay(source_ids=["Source"])
        await session.commit()

        for revision, change, code in (
            (2, {"allowed_source_ids": []}, "source_not_allowed"),
            (3, {"allowed_actor_ids": []}, "actor_not_allowed"),
        ):
            # Establish the old snapshot before another connection commits a revocation.
            assert (await ledger.get_policy(**SCOPE)).revision == revision - 1
            async with sessions.begin() as writer:
                await SqlTenantPlatformService(writer).upsert_policy(_policy(revision=revision, **change))
            with _refused(code, 403):
                await replay()
            await session.commit()
        assert await ledger.list_jobs(**SCOPE) == [job]
        events = await ledger.list_audit_events(**SCOPE)
        assert len([e for e in events if e.action == "reserve_job"]) == 1
        assert {e.refusal_code for e in events if e.category == "access_denied"} == {
            "actor_not_allowed", "cross_tenant_denied", "source_not_allowed",
        }


async def test_audit_rejects_private_text_and_tampering_before_insert(service):
    for text in ("SK-" + "example", "bEaReR sample", "token = example", "client_secret: example",
                 "postgresql://example", "sElEcT * FROM t", "ＳＥＬＥＣＴ\t1", "SELECT/**/1",
                 "INSERT INTO t", "UPDATE t SET x=1", "DROP TABLE t", "DELETE FROM t"):
        with _refused("unsafe_audit_metadata", 422):
            await service.record_audit(_event(count=4, first="safe", note=text))
    with _refused("unsafe_audit_metadata", 422):
        await service.record_audit(_event(**{"api_key": "example"}))
    with _refused("audit_corrupt"):
        await service.record_audit(_event().model_copy(update={"event_digest": "0" * 64}))
    assert await service.list_audit_events(**SCOPE) == []
    original = _event(count=3, checked=True, missing=None, note="ok")
    assert await service.record_audit(original) == original
    second = seal_audit_event(**(original.wire() | {"event_id": "second", "recorded_at": NEXT}))
    await service.record_audit(second)
    assert await service.list_audit_events(**SCOPE, limit=1) == [second]
    assert await service.list_audit_events(**SCOPE) == [second, original]
    with _refused("invalid_limit", 422):
        await service.list_audit_events(**SCOPE, limit=-1)


async def test_private_metadata_keys_and_statements_rejected_on_write_and_offline(service):
    statements = (
        "SHOW TABLES", "DESCRIBE sample", "CALL sample()", "dEsC\tsample", "EXPLAIN SELECT 1",
        "ExPlAiN sample", "EXEC sample", "EXECUTE sample", "PRAGMA table_info(sample)",
        "GRANT role", "REVOKE role", "prefix: ＳＨＯＷ\nTABLES",
    )
    private_names = (
        "private_key", "PRIVATE-Key", "Private.Key", "secret", "password", "paSS.WORD", "passwd", "pwd",
        "token", "api_key", "apikey", "authorization", "credential", "Cookie", "access_key", "client_secret",
        "session_key", "Access.Key", "client--Secret", "SessionKey",
    )
    unsafe = [_event(note=statement) for statement in statements]
    unsafe.extend(_event(**{name: "example"}) for name in private_names)
    unsafe.extend((_event(private_key=False), _event(credential=None), _event(note="session-key")))
    for event in unsafe:
        with _refused("unsafe_audit_metadata", 422):
            await service.record_audit(event)
        for value in (event, event.wire()):
            with _refused("unsafe_audit_metadata", 422):
                verify_platform_receipts_offline(events=[value])
    assert await service.list_audit_events(**SCOPE) == []
    safe = _event(model_calls=1, rows_count=3, note="completed", cached=False)
    assert await service.record_audit(safe) == safe
    assert verify_platform_receipts_offline(events=[safe])["events"] == 1


@pytest.mark.parametrize("alter", ["digest", "body", "column"])
async def test_altered_database_records_fail_closed_even_with_cached_rows(service, alter):
    policy = await service.upsert_policy(_policy())
    job = await service.reserve_job(**RESERVE)
    event = await service.record_audit(_event(note="ok"))
    session = service.session
    # Keep ORM objects alive across a direct SQL change, including edits which Pydantic would trim.
    cached = [await session.scalar(select(table)) for table in (TallyTenantPolicy, TallyPlatformJob)]
    cached.append(await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.event_id == event.event_id)))
    assert all(cached)
    bad_job = {"digest": {"receipt_digest": "a" * 64}, "body": {"body": job.wire() | {"actor_id": "actor "}},
               "column": {"queries_charged": 0}}[alter]
    await session.execute(update(TallyPlatformJob).values(**bad_job, updated_at=TallyPlatformJob.updated_at)
                          .execution_options(synchronize_session=False))
    with _refused("job_corrupt"):
        await service.get_job(**SCOPE, job_id=job.job_id)
    with _refused("job_corrupt"):
        await service.list_jobs(**SCOPE)
    with _refused("job_corrupt"):
        await service.reserve_job(**(RESERVE | {"request_digest": "f" * 64}))
    with _refused("job_corrupt"):
        await service.cancel_job(**SCOPE, job_id=job.job_id, reason="stop")
    with _refused("job_corrupt"):
        await service.check_quota(**QUOTA)

    bad_policy = {"digest": {"policy_digest": "b" * 64},
                  "body": {"body": policy.wire() | {"allow_cross_tenant_read": True}},
                  "column": {"revision": 3}}[alter]
    await session.execute(update(TallyTenantPolicy).values(**bad_policy).execution_options(synchronize_session=False))
    with _refused("policy_corrupt"):
        await service.get_policy(**SCOPE)
    with _refused("policy_corrupt"):
        await service.list_policies(**SCOPE)
    with _refused("policy_corrupt"):
        await service.upsert_policy(_policy(revision=2))
    with _refused("policy_corrupt"):
        await service.check_quota(**QUOTA)

    bad_event = {"digest": {"event_digest": "c" * 64}, "body": {"body": event.wire() | {"metadata": {}}},
                 "column": {"action": "other"}}[alter]
    await session.execute(update(TallyAuditEvent).where(TallyAuditEvent.event_id == event.event_id)
                          .values(**bad_event).execution_options(synchronize_session=False))
    with _refused("audit_corrupt"):
        await service.list_audit_events(**SCOPE)


async def test_verify_typed_and_wire_receipts_offline_without_db_opens(service, monkeypatch):
    policy = await service.upsert_policy(_policy())
    job = await service.reserve_job(**RESERVE)
    event = await service.record_audit(_event(count=1))
    await service.session.commit()
    no_io = Mock(side_effect=AssertionError("offline verification attempted database access"))
    monkeypatch.setattr(Engine, "connect", no_io)
    monkeypatch.setattr(tally_readonly, "connection", no_io)
    monkeypatch.setattr(tally_readonly, "batch", no_io)
    monkeypatch.setattr(engine, "stream_tally_query", no_io)
    assert verify_platform_receipts_offline() == {"policies": 0, "jobs": 0, "events": 0}
    assert verify_platform_receipts_offline(
        policies=[policy, policy.wire()], jobs=(job, job.wire()), events=iter([event, event.wire()]),
    ) == {"policies": 2, "jobs": 2, "events": 2}
    for key, value, code, field in (
        ("policies", policy, "policy_corrupt", "policy_digest"),
        ("jobs", job, "job_corrupt", "receipt_digest"),
        ("events", event, "audit_corrupt", "event_digest"),
    ):
        change = {field: "a" * 64}
        for invalid in (value.wire() | change, value.model_copy(update=change)):
            with _refused(code):
                verify_platform_receipts_offline(**{key: [value, invalid]})
    policy.allowed_actor_ids.append("mutated")
    event.metadata["count"] = 5
    with _refused("policy_corrupt"):
        verify_platform_receipts_offline(policies=[policy])
    with _refused("audit_corrupt"):
        verify_platform_receipts_offline(events=[event])
    missing_field = job.wire()
    del missing_field["attempt"]
    with _refused("job_corrupt"):
        verify_platform_receipts_offline(jobs=[missing_field])
    no_io.assert_not_called()


async def test_host_checks_authenticated_actor_on_every_route(sessions, monkeypatch):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")

    def principal(uid, role):
        return Principal(username=uid, user_id=uid, role=role, verified=True, mode="local", via="session")

    admin, builder, reader = principal("admin", "admin"), principal("builder", "builder"), principal("actor", "user")
    async with sessions() as session:
        for p in (admin, builder, reader):
            session.add(User(id=p.user_id, username=p.username, role=p.role))
        await session.commit()
        policy = _policy(allowed_actor_ids=["actor", "builder"], max_concurrent_jobs=1)
        other = _policy(tenant_id="tenanta", allowed_actor_ids=[])
        with _refused("manage_required", 403):
            await host.upsert_tenant_policy(session, reader, policy.wire())
        with _refused("invalid_tenant_policy", 422):
            await host.upsert_tenant_policy(session, admin, policy.wire() | {"max_daily_queries": 18})
        assert await host.upsert_tenant_policy(session, builder, policy.wire()) == policy.wire()
        unsigned = other.wire()
        del unsigned["policy_digest"]
        assert await host.upsert_tenant_policy(session, admin, unsigned) == other.wire()
        with _refused("actor_not_allowed", 403):
            await host.upsert_tenant_policy(session, builder, _policy(tenant_id="tenanta", revision=2).wire())
        assert len(await host.list_tenant_policies(session, admin)) == 2
        assert await host.list_tenant_policies(session, reader) == [policy.wire()]
        assert len(await host.list_platform_audit(session, reader, **SCOPE, limit=1)) == 1
        assert await host.list_tenant_policies(session, builder, tenant_id="tenanta") == []
        forbidden = {**SCOPE, "tenant_id": "tenanta"}
        with _refused("actor_not_allowed", 403):
            await host.list_platform_audit(session, reader, **forbidden)
        assert len(await host.list_platform_audit(session, admin, **forbidden)) == 1
        with _refused("actor_not_allowed", 403):
            await host.check_tenant_quota(session, reader, forbidden)
        with _refused("cross_tenant_denied", 403):
            await host.check_tenant_quota(session, reader, SCOPE | {"caller_tenant_id": "tenanta"})
        assert (await host.check_tenant_quota(session, reader, SCOPE))["allowed"]

        request = {k: v for k, v in RESERVE.items() if k not in ("now", "actor_id")}
        with _refused("actor_not_allowed", 403):
            await host.reserve_platform_job(session, reader, request | {"actor_id": "admin"})
        with _refused("actor_not_allowed", 403):
            await host.reserve_platform_job(session, reader, request | forbidden)
        with _refused("unknown_tenant_policy", 404):
            await host.reserve_platform_job(session, reader, request | {"tenant_id": "New"})
        job = IdempotentJobReceipt.model_validate(await host.reserve_platform_job(session, reader, request))
        assert job.actor_id == reader.user_id
        assert (await host.reserve_platform_job(session, reader, request))["deduplicated"]
        with _refused("max_concurrent_jobs", 429):
            await host.reserve_platform_job(session, reader, request | {"idempotency_key": "other"})
        cancel = SCOPE | {"reason": "stop"}
        with _refused("unknown_job", 404):
            await host.cancel_platform_job(session, builder, job.job_id, cancel)
        with _refused("unknown_job", 404):
            await host.cancel_platform_job(session, admin, job.job_id, cancel | forbidden)
        assert (await host.cancel_platform_job(session, reader, job.job_id, cancel))["state"] == "cancelled"
        await host.upsert_tenant_policy(session, admin, _policy(revision=2, allowed_actor_ids=[]).wire())
        with _refused("actor_not_allowed", 403):
            await host.reserve_platform_job(session, reader, request)

    async with sessions() as session:
        events = [AuditMetricEvent.model_validate(e) for e in await host.list_platform_audit(session, admin, **SCOPE)]
        assert {e.actor_id for e in events if e.action == "upsert_policy"} == {"admin", "builder"}
        assert {e.refusal_code for e in events if e.outcome == "refused"} == {
            "cross_tenant_denied", "actor_not_allowed", "max_concurrent_jobs",
        }
        assert (await SqlTenantPlatformService(session).get_job(**SCOPE, job_id=job.job_id)).state == "cancelled"
        await session.execute(update(User).where(User.id == reader.user_id).values(disabled=True))
        await session.commit()
        for method, args, kwargs in (
            (host.upsert_tenant_policy, (policy.wire(),), {}),
            (host.list_tenant_policies, (), {}),
            (host.check_tenant_quota, (SCOPE,), {}),
            (host.reserve_platform_job, (request,), {}),
            (host.cancel_platform_job, (job.job_id, cancel), {}),
            (host.list_platform_audit, (), SCOPE),
        ):
            with _refused("identity_changed", 403):
                await method(session, reader, *args, **kwargs)


async def test_concurrent_case_distinct_tenants_do_not_block_each_others_admission(sessions):
    scopes = [SCOPE, SCOPE | {"tenant_id": "tenanta"}]
    async with sessions.begin() as session:
        for scope in scopes:
            await SqlTenantPlatformService(session).upsert_policy(_policy(**scope, max_concurrent_jobs=1))

    async def reserve(scope):
        async with sessions.begin() as session:
            return await SqlTenantPlatformService(session).reserve_job(**(RESERVE | scope))

    receipts = await asyncio.gather(*(reserve(scope) for scope in scopes))
    assert {job.tenant_id for job in receipts} == {"TenantA", "tenanta"}
    assert len({job.job_id for job in receipts}) == 2


async def test_racing_policy_revisions_and_terminal_transitions_have_one_winner(sessions):
    async def revise(revision, limit):
        async with sessions.begin() as session:
            return await SqlTenantPlatformService(session).upsert_policy(
                _policy(revision=revision, max_concurrent_jobs=limit)
            )

    async def one_winner(left, right, code):
        results = await asyncio.gather(left, right, return_exceptions=True)
        failures = [e for e in results if isinstance(e, Exception)]
        assert len(failures) == 1 and isinstance(failures[0], Refusal)
        assert (failures[0].code, failures[0].status) == (code, 409)
        return next(r for r in results if not isinstance(r, Exception))

    for revision in (1, 2):
        policy = await one_winner(revise(revision, 1), revise(revision, 2), "policy_revision_conflict")
    async with sessions.begin() as session:
        service = SqlTenantPlatformService(session)
        assert await service.get_policy(**SCOPE) == policy
        job = await service.reserve_job(**RESERVE)

    async def end(cancel):
        async with sessions.begin() as session:
            ledger = SqlTenantPlatformService(session)
            if cancel:
                return await ledger.cancel_job(**SCOPE, job_id=job.job_id, reason="stop", now=NEXT)
            return await ledger.complete_job(**SCOPE, job_id=job.job_id, result_record_id="result", now=NEXT)

    terminal = await one_winner(end(True), end(False), "job_state_conflict")
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert await ledger.get_job(**SCOPE, job_id=job.job_id) == terminal
        events = await ledger.list_audit_events(**SCOPE)
        assert len([e for e in events if e.action == "upsert_policy"]) == 2
        assert len([e for e in events if e.action in ("cancel_job", "complete_job")]) == 1


async def test_caller_rollback_discards_reservation_policy_and_audit_together(sessions):
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        await ledger.upsert_policy(_policy())
        await ledger.reserve_job(**RESERVE)
        await session.rollback()
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert await ledger.get_policy(**SCOPE) is None
        assert await ledger.list_jobs(**SCOPE) == []
        assert await ledger.list_audit_events(**SCOPE) == []


@pytest.mark.parametrize("use_host", [False, True], ids=["service", "host"])
@pytest.mark.parametrize("synchronize", [True, False], ids=["after_usage", "parallel"])
async def test_already_started_transactions_reserve_both_tenants(sessions, monkeypatch, use_host, synchronize):
    """W4 authenticates before dispatch, so both REPEATABLE READ snapshots predate admission."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    actor = Principal(username="actor", user_id="actor", role="user", verified=True, mode="local", via="session")
    scopes = [SCOPE, SCOPE | {"tenant_id": "tenanta"}]
    async with sessions.begin() as session:
        session.add(User(id=actor.user_id, username=actor.username, role=actor.role))
        for scope in scopes:
            await SqlTenantPlatformService(session).upsert_policy(_policy(**scope, max_concurrent_jobs=1))
        assert await session.scalar(select(TallyPlatformJob)) is None

    if synchronize:
        original = SqlTenantPlatformService._usage
        scanned = set()
        both = asyncio.Event()

        async def after_usage(self, policy, *args, **kwargs):
            usage = await original(self, policy, *args, **kwargs)
            assert usage.active_jobs == 0
            scanned.add(policy.tenant_id)
            if len(scanned) == 2:
                both.set()
            # Hold both empty index ranges concurrently if the engine permits it. A serialized
            # writer must be able to proceed first, so bound only the rendezvous, never the DB calls.
            with suppress(TimeoutError):
                await asyncio.wait_for(both.wait(), timeout=0.5)
            return usage

        monkeypatch.setattr(SqlTenantPlatformService, "_usage", after_usage)

    authenticated = asyncio.Barrier(2)

    async def reserve(scope):
        async with sessions() as session:
            await host.access.validate_actor(session, actor)
            assert session.in_transaction()
            await asyncio.wait_for(authenticated.wait(), timeout=5)
            request = RESERVE | scope
            if use_host:
                data = {k: v for k, v in request.items() if k not in ("now", "actor_id")}
                return IdempotentJobReceipt.model_validate(await host.reserve_platform_job(session, actor, data))
            job = await SqlTenantPlatformService(session).reserve_job(**request)
            await session.commit()
            return job

    receipts = await asyncio.gather(*(reserve(scope) for scope in scopes), return_exceptions=True)
    for receipt in receipts:
        if isinstance(receipt, BaseException):
            raise receipt
    if synchronize:
        assert scanned == {"TenantA", "tenanta"}
    assert len({job.job_id for job in receipts}) == 2
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        for scope, job in zip(scopes, receipts, strict=True):
            assert job.tenant_id == scope["tenant_id"] and not job.deduplicated
            assert await ledger.list_jobs(**scope) == [job]
            assert len([e for e in await ledger.list_audit_events(**scope) if e.action == "reserve_job"]) == 1


async def test_authenticated_reservations_fit_two_connection_pool(sessions, monkeypatch):
    """Both requests hold a connection before admission. There is no third slot for a lock."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    actor = Principal(username="actor", user_id="actor", role="user", verified=True, mode="local", via="session")
    scopes = [SCOPE, SCOPE | {"tenant_id": "tenanta"}]
    async with sessions.begin() as session:
        session.add(User(id=actor.user_id, username=actor.username, role=actor.role))
        for scope in scopes:
            await SqlTenantPlatformService(session).upsert_policy(_policy(**scope))

    bind = sessions.kw["bind"]
    limited = create_async_engine(bind.url, pool_size=2, max_overflow=0, pool_timeout=1,
                                  execution_options=bind.get_execution_options())
    factory = async_sessionmaker(limited, expire_on_commit=False)
    if limited.dialect.name == "postgresql":
        # Exercise the production path where the old cluster mutex shared the request pool.
        monkeypatch.setattr(mutex, "settings", SimpleNamespace(db_dialect="postgresql"))
        monkeypatch.setattr(base, "session_engine", lambda: limited)
    connections = []

    @sql_event.listens_for(limited.sync_engine, "checkout")
    def checkout(connection, *_):
        connections.append(id(connection))

    authenticated = asyncio.Barrier(2)

    async def reserve(scope):
        async with factory() as session:
            await host.access.validate_actor(session, actor)
            await asyncio.wait_for(authenticated.wait(), timeout=5)
            data = {k: v for k, v in (RESERVE | scope).items() if k not in ("now", "actor_id")}
            return IdempotentJobReceipt.model_validate(await host.reserve_platform_job(session, actor, data))

    try:
        results = await asyncio.gather(*(reserve(scope) for scope in scopes), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        assert len(connections) == len(set(connections)) == 2
        assert limited.pool.checkedout() == 0
    finally:
        await limited.dispose()
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        assert len({job.job_id for job in results}) == 2
        for scope, job in zip(scopes, results, strict=True):
            assert await ledger.list_jobs(**scope) == [job]


@pytest.mark.parametrize("synchronize", [True, False], ids=["after_quota", "parallel"])
async def test_check_quota_then_reserve_in_same_transaction(sessions, synchronize):
    """Audit an allowed preview, then reserve with no commit or rollback by the caller in between."""
    scopes = [SCOPE, SCOPE | {"tenant_id": "tenanta"}]
    async with sessions.begin() as session:
        for scope in scopes:
            await SqlTenantPlatformService(session).upsert_policy(_policy(**scope, max_concurrent_jobs=1))
        assert await session.scalar(select(TallyPlatformJob)) is None

    ready = asyncio.Barrier(2)

    async def reserve(scope):
        async with sessions() as session:
            ledger = SqlTenantPlatformService(session)
            connection = await session.connection()
            queries = []

            def capture(_conn, _cursor, sql, *_):
                queries.append(sql.lower())

            sql_event.listen(connection.sync_connection, "before_cursor_execute", capture)
            try:
                preview = await ledger.check_quota(**(QUOTA | scope))
                assert preview.allowed and preview.usage.active_jobs == 0
                assert session.in_transaction()
                preview_sql = list(queries)
                queries.clear()
                # SQLite holds its single writer slot for the audit insert until commit.
                if synchronize and connection.dialect.name != "sqlite":
                    await asyncio.wait_for(ready.wait(), timeout=5)
                job = await ledger.reserve_job(**(RESERVE | scope))
            finally:
                sql_event.remove(connection.sync_connection, "before_cursor_execute", capture)
            assert session.in_transaction()
            assert all("commit" not in q and "get_lock(" not in q and "release_lock(" not in q for q in queries)
            if connection.dialect.name == "postgresql":
                assert "pg_advisory_xact_lock(" in queries[0]
            if connection.dialect.name == "mysql":
                assert "tally_tenant_policies.id" in queries[0] and "order by" in queries[0]
                reads = [q for q in queries if q.startswith("select")]
                assert len(reads) == 4 and all("for update" in q for q in reads)
                assert ["tally_platform_jobs" in q for q in reads] == [False, False, True, True]
            await session.commit()
            assert all("for update" not in q and "for share" not in q and "lock in share mode" not in q
                       for q in preview_sql)
            writes = [q for q in preview_sql if not q.startswith("select") and q != "begin"]
            assert len(writes) == 1 and writes[0].startswith("insert") and "tally_audit_events" in writes[0]
            return job

    results = await asyncio.gather(*(reserve(scope) for scope in scopes), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    assert len({job.job_id for job in results}) == 2
    async with sessions() as session:
        ledger = SqlTenantPlatformService(session)
        for scope, job in zip(scopes, results, strict=True):
            assert await ledger.list_jobs(**scope) == [job]
            audits = await ledger.list_audit_events(**scope)
            assert [e.action for e in audits].count("check_quota") == 2
            assert [e.action for e in audits].count("reserve_job") == 1


async def test_rollback_after_cancel_and_conflicting_retry_restores_job(service, sessions):
    await service.upsert_policy(_policy())
    original = await service.reserve_job(**RESERVE)
    await service.session.commit()

    cancelled = await service.cancel_job(**SCOPE, job_id=original.job_id, reason="stop", now=NEXT)
    assert cancelled.state == "cancelled"
    with _refused("idempotency_conflict"):
        await service.reserve_job(**(RESERVE | {"request_digest": digest(["changed"])}))
    await service.session.rollback()

    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.list_jobs(**SCOPE) == [original]
        events = await reader.list_audit_events(**SCOPE)
        assert [e.action for e in events if e.category == "job"] == ["reserve_job"]


def _trace_savepoint(connection):
    statements = []

    @sql_event.listens_for(connection.sync_connection, "before_cursor_execute")
    def trace(_conn, _cursor, sql, *_):
        statements.append("ROLLBACK TO" if sql.startswith("ROLLBACK TO") else sql.split()[0].upper())

    return statements


async def _cancel_in_first_savepoint(sessions, job, entry):
    with _refused("idempotency_conflict"):
        async with sessions.begin() as session:
            connection = await session.connection()
            statements = _trace_savepoint(connection)
            if entry == "validate_actor":
                actor = Principal(username="actor", user_id="actor", role="user", verified=True,
                                  mode="local", via="session")
                await host.access.validate_actor(session, actor)
            elif entry == "policy_first":
                assert (await SqlTenantPlatformService(session).get_policy(**SCOPE)).revision == 1
            async with session.begin_nested():
                ledger = SqlTenantPlatformService(session)
                if entry == "nested_policy":
                    assert (await ledger.get_policy(**SCOPE)).revision == 1
                result = await ledger.cancel_job(**SCOPE, job_id=job.job_id, reason="stop", now=NEXT)
                assert result.state == "cancelled"
            if connection.dialect.name == "sqlite":
                assert (await connection.get_raw_connection()).driver_connection.in_transaction
                assert statements.count("BEGIN") == 1 and "ROLLBACK" not in statements
                assert statements.index("BEGIN") < statements.index("SAVEPOINT") < statements.index("RELEASE")
            await ledger.reserve_job(**(RESERVE | {"request_digest": digest(["changed"])}))


async def _revoke_after_read_only_savepoint(sessions, job, *, rollback_inner):
    async with sessions.begin() as session:
        ledger = SqlTenantPlatformService(session)
        connection = await session.connection()
        statements = _trace_savepoint(connection)
        assert (await ledger.get_policy(**SCOPE)).revision == 1
        async with session.begin_nested():
            assert await ledger.list_jobs(**SCOPE) == [job]
            if rollback_inner:
                async with session.begin_nested() as inner:
                    assert await ledger.list_jobs(**SCOPE) == [job]
                    await inner.rollback()
                if connection.dialect.name == "sqlite":
                    assert (await connection.get_raw_connection()).driver_connection.in_transaction
                    assert connection.info["sqlite_sp_depth"] == 1
        if connection.dialect.name == "sqlite":
            assert not (await connection.get_raw_connection()).driver_connection.in_transaction
            assert statements.count("ROLLBACK") == 1
            assert statements[statements.index("RELEASE") + 1] == "ROLLBACK"
        async with sessions.begin() as writer:
            await SqlTenantPlatformService(writer).upsert_policy(_policy(revision=2, allowed_actor_ids=[]))
        with _refused("actor_not_allowed", 403):
            await ledger.reserve_job(**(RESERVE | {"idempotency_key": "other"}))


_SAVEPOINT_CASES = ("validate_actor", "nested_policy", "read_only", "nested_rollback")


async def _check_first_savepoint(sessions, case):
    async with sessions.begin() as session:
        session.add(User(id="actor", username="actor", role="user"))
        ledger = SqlTenantPlatformService(session)
        await ledger.upsert_policy(_policy())
        job = await ledger.reserve_job(**RESERVE, requested_model_calls=2)
    if case in ("read_only", "nested_rollback"):
        await _revoke_after_read_only_savepoint(sessions, job, rollback_inner=case == "nested_rollback")
    else:
        await _cancel_in_first_savepoint(sessions, job, case)
    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.list_jobs(**SCOPE) == [job]
        restored = await reader.get_job(**SCOPE, job_id=job.job_id)
        assert restored == job
        assert (restored.state, restored.queries_charged, restored.model_calls_charged) == ("queued", 1, 2)
        assert all(event.action != "cancel_job" for event in await reader.list_audit_events(**SCOPE))


async def test_outer_rollback_restores_job_after_released_cancellation_savepoint(sessions):
    await _check_first_savepoint(sessions, "policy_first")


@pytest.mark.parametrize("case", _SAVEPOINT_CASES)
async def test_first_savepoint_on_fixture_engine(sessions, monkeypatch, case):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    if sessions.kw["bind"].dialect.name == "sqlite":
        async with sessions() as session:
            assert await session.scalar(sql_text("PRAGMA journal_mode")) == "delete"
    await _check_first_savepoint(sessions, case)


@pytest.mark.sqlite_only
@pytest.mark.parametrize("case", ("policy_first", *_SAVEPOINT_CASES))
async def test_first_savepoint_on_wal_session_local(tmp_path, monkeypatch, case):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    assert sql_event.contains(Engine, "savepoint", host._begin_before_savepoint)
    host._install_sqlite_savepoint_guard()  # Repeated installation must not double-count nested savepoints.
    # Use the application's session factory and WAL settings with a pool local to this test's event loop.
    wal = base.make_engine(f"sqlite+aiosqlite:///{tmp_path}/wal.db")
    monkeypatch.setitem(base.SessionLocal.kw, "bind", wal)
    try:
        async with wal.begin() as conn:
            assert await conn.scalar(sql_text("PRAGMA journal_mode")) == "wal"
            await conn.run_sync(Base.metadata.create_all, tables=_TABLES, checkfirst=False)
        await _check_first_savepoint(base.SessionLocal, case)
    finally:
        await wal.dispose()


async def _probe_sqlite_import_order(case, journal, data_dir, receipt):
    """Executed as source in a fresh interpreter, without importing this test module."""
    from app.tally.host import access

    original = IdempotentJobReceipt.model_validate_json(receipt)
    scope = {"tenant_id": original.tenant_id, "space_id": original.space_id}
    key = {**scope, "job_id": original.job_id}
    request = {**scope, "actor_id": original.actor_id, "kind": original.kind,
               "idempotency_key": original.idempotency_key, "request_digest": digest(["changed"])}
    actor = Principal(username="actor", user_id="actor", role="user", verified=True, mode="local", via="session")
    if case == "rebind":
        from app.tally.host import platform_v5

        old_engine = base.engine
        await base.rebind_sqlite_data_dir(data_dir)
        assert base.engine is not old_engine
    if journal == "delete":
        # Leave the fixture in rollback-journal mode on each new application connection.
        sql_event.remove(base.engine.sync_engine, "connect", base._set_sqlite_pragma)
    try:
        with _refused("idempotency_conflict"):
            async with base.SessionLocal.begin() as session:
                conn = await session.connection()
                assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one() == journal
                statements = _trace_savepoint(conn)
                async with session.begin_nested():
                    await access.validate_actor(session, actor)
                    assert "SAVEPOINT" in statements
                    if case == "cold":
                        assert "app.tally.host.platform_v5" not in sys.modules
                        from app.tally.host import platform_v5

                    ledger = platform_v5.SqlTenantPlatformService(session)
                    policy = await ledger.get_policy(**scope)
                    assert policy and policy.revision == 1
                    if case == "rebind":
                        assert statements.index("BEGIN") < statements.index("SAVEPOINT")
                        cancelled = await ledger.cancel_job(**key, reason="stop", now=original.created_at)
                        assert cancelled.state == "cancelled"
                    else:
                        assert "BEGIN" not in statements
                        assert await ledger.list_policies(**scope) == [policy]
                        assert await ledger.get_job(**key) == original
                        assert await ledger.list_jobs(**scope) == [original]
                        audit = (await ledger.list_audit_events(**scope))[0]
                        for write, kwargs in (
                            (ledger.cancel_job, key | {"reason": "stop"}),
                            (ledger.reserve_job, request),
                            (ledger.upsert_policy, {"policy": policy}),
                            (ledger.record_audit, {"event": audit}),
                        ):
                            with _refused("unsafe_nested_transaction"):
                                await write(**kwargs)
                        with _refused("unsafe_nested_transaction"):
                            await platform_v5._sqlite_writer(session, True)
                        async with session.begin_nested():
                            with _refused("unsafe_nested_transaction"):
                                await ledger.cancel_job(**key, reason="stop")
                        assert not {"UPDATE", "INSERT", "DELETE"} & set(statements)
                await ledger.reserve_job(**request)
        async with base.SessionLocal() as session:
            ledger = platform_v5.SqlTenantPlatformService(session)
            job = await ledger.get_job(**key)
            assert job == original and (job.state, job.queries_charged, job.model_calls_charged) == ("queued", 1, 2)
            assert all(event.action != "cancel_job" for event in await ledger.list_audit_events(**scope))
            assert (await ledger.start_job(**key, now=original.created_at)).state == "running"
            await session.rollback()
    finally:
        await base.engine.dispose()


@pytest.mark.parametrize(("case", "journal"), [("rebind", "wal"), ("cold", "wal"), ("cold", "delete")])
async def test_sqlite_savepoint_import_order(tmp_path, case, journal):
    # Seed outside the child so no service construction can install listeners on its engine.
    data_dir = tmp_path / "seeded"
    data_dir.mkdir()
    url = f"sqlite+aiosqlite:///{data_dir}/agentlab.db"
    seed = base.make_engine(url) if journal == "wal" else create_async_engine(url)
    try:
        async with seed.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=_TABLES, checkfirst=False)
        async with async_sessionmaker(seed).begin() as session:
            session.add(User(id="actor", username="actor", role="user"))
            ledger = SqlTenantPlatformService(session)
            await ledger.upsert_policy(_policy())
            original = await ledger.reserve_job(**RESERVE, requested_model_calls=2)
    finally:
        await seed.dispose()

    backend = Path(__file__).resolve().parents[1]
    env = dict(os.environ, AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_AUTH_MODE="local", AGENTLAB_DATABASE_URL="",
               AGENTLAB_DATA_DIR=str(tmp_path / "initial" if case == "rebind" else data_dir),
               PYTHONPATH=os.pathsep.join([str(backend), str(backend.parent / "packages/harness/src")]))
    script = """
import asyncio, sys, pytest
from contextlib import contextmanager
from sqlalchemy import event as sql_event
from app.api.deps import Principal
from app.db import base
from app.tally.contracts import Refusal, digest
from app.tally.v2_contracts import IdempotentJobReceipt
"""
    script += "\n".join(inspect.getsource(fn) for fn in (_refused, _trace_savepoint, _probe_sqlite_import_order))
    script += "\nasyncio.run(_probe_sqlite_import_order(*sys.argv[1:]))"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, case, journal, str(data_dir), original.model_dump_json()],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


async def test_rollback_discards_successful_reservation_against_committed_policy(service, sessions):
    await service.upsert_policy(_policy())
    await service.session.commit()
    await service.reserve_job(**RESERVE)
    await service.session.rollback()
    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.list_jobs(**SCOPE) == []
        assert [e.action for e in await reader.list_audit_events(**SCOPE)] == ["upsert_policy"]


@asynccontextmanager
async def _competing_reservation(sessions):
    """Run a second transaction while the caller holds an uncommitted ledger change."""
    submitted = asyncio.Event()

    async def reserve():
        async with sessions.begin() as session:
            connection = await session.connection()

            @sql_event.listens_for(connection.sync_connection, "before_cursor_execute", once=True)
            def on_statement(*_):
                submitted.set()

            try:
                return await SqlTenantPlatformService(session).reserve_job(**(RESERVE | {"idempotency_key": "other"}))
            except Refusal as exc:
                return exc

    async with asyncio.timeout(8), asyncio.TaskGroup() as group:
        contender = group.create_task(reserve())
        await submitted.wait()
        # Give the other connection a chance to acquire a conflicting lock or admit too early.
        done, _ = await asyncio.wait([contender], timeout=0.15)
        assert not done, "reservation finished before the pending change committed"
        yield contender


async def test_reservation_waits_for_pending_settlement_before_charging(service, sessions):
    await service.upsert_policy(_policy(max_daily_queries=2))
    job = await service.reserve_job(**RESERVE)
    await service.session.commit()

    settled = await service.complete_job(**SCOPE, job_id=job.job_id, result_record_id="result",
                                         queries_charged=2, now=NOW)
    async with _competing_reservation(sessions) as contender:
        await service.session.commit()
    error = contender.result()
    assert isinstance(error, Refusal) and (error.code, error.status) == ("max_daily_queries", 429)
    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.list_jobs(**SCOPE) == [settled]
        assert (await reader.check_quota(**QUOTA)).usage.daily_queries_used == 2


@pytest.mark.parametrize("change", ["revocation", "last_slot", "same_key"])
async def test_nested_reservation_sees_current_policy_and_jobs(sessions, change):
    policy = _policy(max_concurrent_jobs=1)
    async with sessions.begin() as session:
        ledger = SqlTenantPlatformService(session)
        await ledger.upsert_policy(policy)
        job = await ledger.reserve_job(**RESERVE) if change == "revocation" else None

    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.get_policy(**SCOPE) == policy
        assert await reader.list_jobs(**SCOPE) == ([job] if job else [])
        async with sessions.begin() as writer:
            ledger = SqlTenantPlatformService(writer)
            if change == "revocation":
                await ledger.upsert_policy(_policy(revision=2, allowed_actor_ids=[]))
            else:
                job = await ledger.reserve_job(**RESERVE)

        assert job is not None
        async with session.begin_nested():
            if change == "revocation":
                with _refused("actor_not_allowed", 403):
                    await reader.reserve_job(**RESERVE)
            elif change == "last_slot":
                with _refused("max_concurrent_jobs", 429):
                    await reader.reserve_job(**(RESERVE | {"idempotency_key": "other"}))
            else:
                replay = await reader.reserve_job(**RESERVE)
                assert replay.job_id == job.job_id and replay.deduplicated
        await session.commit()

    async with sessions() as session:
        assert await SqlTenantPlatformService(session).list_jobs(**SCOPE) == [job]


async def test_policy_revision_then_reserve_while_second_reservation_waits(service, sessions):
    await service.upsert_policy(_policy(max_concurrent_jobs=1))
    await service.session.commit()
    revision = await service.upsert_policy(_policy(revision=2, max_concurrent_jobs=2))
    async with _competing_reservation(sessions) as contender:
        first = await service.reserve_job(**RESERVE)
        await service.session.commit()
    second = contender.result()
    assert isinstance(second, IdempotentJobReceipt) and first.job_id != second.job_id
    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.get_policy(**SCOPE) == revision
        assert {j.job_id for j in await reader.list_jobs(**SCOPE)} == {first.job_id, second.job_id}


async def test_cancel_then_reserve_while_second_reservation_waits(service, sessions):
    await service.upsert_policy(_policy(max_concurrent_jobs=2))
    original = await service.reserve_job(**(RESERVE | {"idempotency_key": "original"}))
    await service.session.commit()
    cancelled = await service.cancel_job(**SCOPE, job_id=original.job_id, reason="stop", now=NOW)
    async with _competing_reservation(sessions) as contender:
        first = await service.reserve_job(**RESERVE)
        await service.session.commit()
    second = contender.result()
    assert isinstance(second, IdempotentJobReceipt) and first.job_id != second.job_id
    async with sessions() as session:
        reader = SqlTenantPlatformService(session)
        assert await reader.get_job(**SCOPE, job_id=original.job_id) == cancelled
        assert {j.job_id for j in await reader.list_jobs(**SCOPE) if j.state == "queued"} == {
            first.job_id, second.job_id,
        }
