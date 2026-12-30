"""R-P5-1. Real SQL races, explicit routing refusals and offline replay across a rollback."""
from __future__ import annotations

import asyncio
import json
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import LargeBinary, cast, delete, event, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentlab_harness import attribution
from agentlab_harness.attribution.diagnostics import extract_scope_filters_for_metric, find_unmapped_explicit_filters
from agentlab_harness.config import HarnessConfig
from app.api import deps
from app.chat import turn_attribution
from app.db.base import Base, new_id, utcnow
from app.db.models import Run, User
from app.db.models_tally import (
    TallyAuditEvent, TallyCutoverRoute, TallyHead, TallyRecord, TallyRelease, TallyTenantPolicy, TallyWindow,
)
from app.tally.contracts import Refusal, digest
from app.tally.host import access, canvas, cutover, gateway, learning, monitor, service, trials
from app.tally.tsm import graph
from app.tally.v2_contracts import ExecutionRequestV2
from app.tally.v2_contracts.phase5_platform import (
    AuditMetricEvent, CutoverRegistryEntry, CutoverRouter, CutoverRouteDecision,
    compute_audit_event_digest, compute_cutover_decision_digest, seal_cutover_entry, seal_tenant_policy,
)
from app.tally.workflow import Task
from tests import test_tally_m1_registration as fixtures
from tests import test_tally_p2_host_bitemporal_ui as phase2
from tests import test_tally_v2_w4_host as signed
from tests.test_tally_p3_e2e_integration import offline

ADMIN = deps.Principal(username=None, via="off")
SCOPE = dict(tenant_id="TenantA", space_id="workspace", object_id="measure", purpose="gateway")
SURFACES = [
    ("chat_attribution", "attribution"), ("harness_diagnostics", "attribution"),
    ("gateway_mcp_a2a", "gateway"), ("canvas_workflow", "workflow"),
    ("monitoring_watch", "monitor"), ("weekly_report", "report"),
]


def entry(**changes):
    base = dict(SCOPE, entry_id="cut_" + new_id(), writer_authority="tsm2", release_id="rel",
                enabled_surfaces=["gateway_mcp_a2a"], updated_at=utcnow(), updated_by="off")
    return seal_cutover_entry(**{**base, **changes})


@pytest.fixture
async def session(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "off")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/routes.db")
    tables = [TallyHead, TallyRelease, TallyCutoverRoute, TallyTenantPolicy, TallyAuditEvent]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=[table.__table__ for table in tables])
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            s.add_all([
                TallyRelease(id="rel", family="family", version=1, actor="local", actor_id="off",
                             space_id=SCOPE["space_id"], object_id=SCOPE["object_id"], binding_key="binding",
                             draft_id="draft", manifest={}, fingerprint=digest({})),
                TallyHead(family="family", release_id="rel"),
            ])
            await s.commit()
            yield s
    finally:
        await engine.dispose()


@contextmanager
def refused(code, status=409):
    with pytest.raises(Refusal) as caught:
        yield
    assert (caught.value.code, caught.value.status) == (code, status)
    return caught.value


def denied(decision, code):
    assert not decision.allowed and decision.fallback_blocked
    assert decision.refusal.code == code and decision.refusal.fallback_blocked
    assert decision.decision_digest == compute_cutover_decision_digest(decision)


async def test_revision_chain_scope_and_actor_isolation(session):
    router = cutover.SqlCutoverRouter(session)
    assert isinstance(router, CutoverRouter)
    no_route = await router.resolve_route(**SCOPE, surface="gateway_mcp_a2a")
    assert no_route.allowed and no_route.registry_revision == 0 and no_route.resolved_authority == "legacy"
    first = entry()
    with refused("cutover_revision_conflict"):
        await router.set_entry(entry(revision=2, previous_authority="legacy"))
    await router.set_entry(first)
    for stale in (first, entry(revision=3, previous_authority="tsm2"), entry(revision=2, previous_authority="legacy")):
        with refused("cutover_revision_conflict"):
            await router.set_entry(stale)
    lower = dict(SCOPE, tenant_id="tenanta")
    assert await router.get_entry(**lower) is None
    denied(await router.resolve_route(**lower, surface="gateway_mcp_a2a"), "tenant_mismatch")
    second = await router.set_entry(entry(tenant_id="tenanta", writer_authority="legacy", release_id=None))
    assert await router.get_entry(**SCOPE) == first and await router.get_entry(**lower) == second
    assert await cutover.list_cutover_routes(session, ADMIN, tenant_id="TenantA") == [first.wire()]
    assert await cutover.list_cutover_routes(session, ADMIN, tenant_id="tenanta") == [second.wire()]
    assert await cutover.list_cutover_routes(session, ADMIN, space_id="Workspace") == []
    assert await router.get_entry(**dict(SCOPE, purpose="workflow")) is None
    assert await router.get_entry(**dict(SCOPE, object_id="Measure")) is None
    legacy = await router.resolve_route(**lower, surface="gateway_mcp_a2a")
    assert legacy.allowed and legacy.registry_revision == 1 and legacy.resolved_authority == "legacy"
    session.info["tenant_id"] = "tenanta"
    assert await cutover.list_cutover_routes(session, ADMIN) == [second.wire()]
    with refused("tenant_mismatch", 403):
        await cutover.list_cutover_routes(session, ADMIN, tenant_id="TenantA")
    with refused("tenant_mismatch", 403):
        await router.get_entry(**SCOPE)
    with refused("tenant_mismatch", 403):
        await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
    denied(await router.resolve_route(**SCOPE, surface="gateway_mcp_a2a"), "tenant_mismatch")


async def test_explicit_caller_transaction_controls_both_route_and_audit(session):
    async with session.begin() as transaction:
        await cutover.set_cutover_route(session, ADMIN, entry().wire())
        # The fixture has a current head but lacks an approved release definition.
        with refused("release_unavailable"):
            await cutover.enforce_surface_cutover(session, **SCOPE, surface="gateway_mcp_a2a")
        await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
        verdict = await cutover.enforce_surface_cutover(session, **SCOPE, surface="gateway_mcp_a2a")
        assert verdict.allowed and verdict.resolved_authority == "legacy" and verdict.registry_revision == 2
        assert len((await session.scalars(select(TallyAuditEvent))).all()) == 4
        await transaction.rollback()
    assert await session.scalar(select(TallyCutoverRoute)) is None
    assert await session.scalar(select(TallyAuditEvent)) is None


@pytest.mark.parametrize("revision", [1, 2])
async def test_simultaneous_writers_cannot_both_commit(session, revision):
    if revision == 2:
        await cutover.SqlCutoverRouter(session).set_entry(entry())
        await session.commit()
    barrier = asyncio.Barrier(2)
    factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def compete():
        async with factory() as other:
            router = cutover.SqlCutoverRouter(other)
            get_entry = router.get_entry

            async def simultaneous_read(*args):
                prior = await get_entry(*args)
                await asyncio.wait_for(barrier.wait(), timeout=5)
                return prior

            proposed = entry(revision=revision, previous_authority=None if revision == 1 else "tsm2")
            with patch.object(router, "get_entry", simultaneous_read):
                try:
                    await router.set_entry(proposed)
                    await other.commit()
                except Refusal as exc:
                    assert exc.status == 409 and exc.code == "cutover_revision_conflict"
                    return None
                return proposed

    winners = [value for value in await asyncio.gather(compete(), compete()) if value]
    assert winners == [await cutover.SqlCutoverRouter(session).get_entry(**SCOPE)]
    events = (await session.scalars(select(TallyAuditEvent))).all()
    assert len(events) == revision
    assert winners[0].entry_digest in {row.body["metadata"]["entry_digest"] for row in events}


@pytest.mark.parametrize("column", ["entry_digest", "body", "revision", "writer_authority", "actor_id", "release_id"])
async def test_corrupt_wire_or_denormalized_column_blocks_all_reads(session, column):
    router = cutover.SqlCutoverRouter(session)
    saved = await router.set_entry(entry())
    values = dict(entry_digest="0" * 64, body=dict(saved.wire(), updated_by="altered"), revision=3,
                  writer_authority="legacy", actor_id="altered", release_id="other")
    await session.execute(update(TallyCutoverRoute).values(**{column: values[column]}))
    await session.commit()
    with refused("cutover_corrupt"):
        await router.get_entry(**SCOPE)
    with refused("cutover_corrupt"):
        await cutover.list_cutover_routes(session, ADMIN)
    with refused("cutover_corrupt"):
        await router.resolve_route(**SCOPE, surface="gateway_mcp_a2a")
    with refused("cutover_corrupt"):
        await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
    # Neither precondition may depend on or disclose the corrupt registry row.
    denied(await router.resolve_route(**SCOPE, surface="gateway_mcp_a2a", authorized=False),
           "unauthorized_cutover_object")
    denied(await router.resolve_route(**SCOPE, surface="gateway_mcp_a2a", authorized=False,
                                      unmapped_filters=["unknown"]), "unmapped_filter_dropped")


@pytest.mark.parametrize("surface,purpose", SURFACES)
async def test_no_silent_fallback_on_any_surface(session, surface, purpose):
    router = cutover.SqlCutoverRouter(session)
    request = dict(SCOPE, purpose=purpose, surface=surface)
    other = "weekly_report" if surface != "weekly_report" else "chat_attribution"
    first = await router.set_entry(entry(purpose=purpose, enabled_surfaces=[other]))
    denied(await router.resolve_route(**request), "cutover_active")
    with refused("cutover_active"):
        await cutover.enforce_surface_cutover(session, **request)
    active = await router.set_entry(entry(**dict(first.wire(), revision=2, previous_authority="tsm2",
                                                 enabled_surfaces=[surface])))
    decision = await router.resolve_route(**request)
    assert decision.allowed and decision.resolved_authority == "tsm2"
    assert decision.registry_revision == active.revision and decision.release_id == "rel"
    assert decision.decision_digest == compute_cutover_decision_digest(decision)
    with refused("cutover_active"):
        await cutover.enforce_surface_cutover(session, **request, expected_authority="legacy")
    with refused("unauthorized_cutover_object", 403):
        await cutover.enforce_surface_cutover(session, **request, authorized=False)
    denied(await router.resolve_route(**request, authorized=False), "unauthorized_cutover_object")
    denied(await router.resolve_route(**dict(request, tenant_id="tenanta")), "tenant_mismatch")
    filters = await router.resolve_route(**request, unmapped_filters=["field", "field", "axis"])
    denied(filters, "unmapped_filter_dropped")
    assert filters.refusal.unmapped_filters == ["field", "axis"]
    await session.execute(update(TallyHead).values(paused=True))
    denied(await router.resolve_route(**request), "release_unavailable")
    await session.execute(delete(TallyRelease))
    denied(await router.resolve_route(**request), "release_unavailable")
    with refused("release_unavailable"):
        await cutover.enforce_surface_cutover(session, **request)


async def test_release_required_by_default_and_unavailable_routes_cannot_be_enabled(session):
    with refused("release_unavailable"):
        await cutover.set_cutover_route(session, ADMIN, entry(release_id="missing").wire())
    with refused("tenant_mismatch", 403):
        await cutover.set_cutover_route(session, ADMIN, entry(space_id="elsewhere").wire())
    with refused("unauthorized_cutover_object", 403):
        await cutover.set_cutover_route(session, ADMIN, entry(object_id="other").wire())
    await session.execute(update(TallyHead).values(paused=True))
    with refused("release_unavailable"):
        await cutover.set_cutover_route(session, ADMIN, entry().wire())
    assert await cutover.list_cutover_routes(session, ADMIN) == []
    pure = cutover.SqlCutoverRouter(session, verify_release=False)
    await pure.set_entry(entry(release_id="missing"))
    assert (await pure.resolve_route(**SCOPE, surface="gateway_mcp_a2a")).allowed
    denied(await cutover.SqlCutoverRouter(session).resolve_route(**SCOPE, surface="gateway_mcp_a2a"),
           "release_unavailable")


async def test_host_requires_manager_verifies_seals_and_honors_tenant_policy(session):
    reader = deps.Principal(username=None, role="user", via="off")
    with refused("manage_required", 403):
        await cutover.set_cutover_route(session, reader, entry().wire())
    with refused("manage_required", 403):
        await cutover.rollback_cutover_route(session, reader, SCOPE)
    with refused("invalid_cutover_entry", 422):
        await cutover.set_cutover_route(session, ADMIN, dict(entry().wire(), entry_digest="0" * 64))
    with refused("cutover_actor_mismatch", 403):
        await cutover.set_cutover_route(session, ADMIN, entry(updated_by="another").wire())
    saved = await cutover.set_cutover_route(session, ADMIN, dict(
        SCOPE, enabled_surfaces=["gateway_mcp_a2a"], writer_authority="tsm2", release_id="rel", updated_by="another"))
    assert CutoverRegistryEntry.model_validate(saved).updated_by == "off"
    policy = seal_tenant_policy(tenant_id="TenantA", space_id="workspace", allowed_actor_ids=["someone_else"])
    session.add(TallyTenantPolicy(tenant_id=policy.tenant_id, space_id=policy.space_id, revision=1,
                                  actor_id="off", body=policy.wire(), policy_digest=policy.policy_digest))
    await session.commit()
    assert await cutover.list_cutover_routes(session, ADMIN) == []
    request = dict(SCOPE, surface="gateway_mcp_a2a", authorized=True)
    with refused("unauthorized_cutover_object", 403):
        await cutover.resolve_cutover_route(session, ADMIN, request)
    for caller in ({}, {"p": ADMIN}, {"actor_id": "off"}, {"p": ADMIN, "actor_id": "someone_else"}):
        with refused("unauthorized_cutover_object", 403):
            await cutover.enforce_surface_cutover(session, **request, **caller)
    with refused("unauthorized_cutover_object", 403):
        await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
    assert await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route")) is None
    allowed = await cutover.enforce_surface_cutover(session, **request, actor_id="someone_else")
    assert allowed.allowed
    audit = await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route"))
    assert audit.actor_id == "someone_else"


@pytest.mark.parametrize("filters", [[""], ["   "], ["axis", ""], ["not valid"], [" axis "], ["x" * 97], [None]])
async def test_invalid_unmapped_key_is_422_before_routing(session, filters):
    router = cutover.SqlCutoverRouter(session)
    await router.set_entry(entry())
    request = dict(SCOPE, surface="gateway_mcp_a2a", unmapped_filters=filters)
    with patch.object(cutover.SqlCutoverRouter, "get_entry", side_effect=AssertionError("route lookup")):
        with refused("invalid_request", 422):
            await cutover.resolve_cutover_route(session, ADMIN, request)
        with refused("invalid_request", 422):
            await cutover.enforce_surface_cutover(session, **request)
        with refused("invalid_request", 422):
            await router.resolve_route(**request)
    assert await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route")) is None


@pytest.mark.parametrize("extra", [{}, {"authorized": False}, {"unmapped_filters": ["unknown"]}])
async def test_tenant_mismatch_never_appends_foreign_actor_to_target_audit(session, extra):
    session.info["tenant_id"] = "TenantA"
    request = dict(SCOPE, tenant_id="tenanta", surface="gateway_mcp_a2a", **extra)
    with refused("tenant_mismatch", 403):
        await cutover.resolve_cutover_route(session, ADMIN, request)
    with refused("tenant_mismatch", 403):
        await cutover.enforce_surface_cutover(session, **request)
    denied(await cutover.SqlCutoverRouter(session).resolve_route(**request), "tenant_mismatch")
    assert await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.tenant_id == "tenanta")) is None


async def test_invalid_definition_and_pending_record_edits_cannot_cross_host_boundary(session):
    await cutover.set_cutover_route(session, ADMIN, entry().wire())
    # The router fixture has a current head but no approved definition.
    verdict = await cutover.resolve_cutover_route(session, ADMIN, dict(SCOPE, surface="gateway_mcp_a2a"))
    denied(CutoverRouteDecision.model_validate(verdict), "release_unavailable")
    pending = TallyRecord(id=new_id())
    session.add(pending)
    with refused("cutover_record_mutation"):
        await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
    with refused("cutover_record_mutation"):
        await cutover.set_cutover_route(session, ADMIN, entry(revision=2, previous_authority="tsm2").wire())
    session.expunge(pending)
    assert (await cutover.SqlCutoverRouter(session).get_entry(**SCOPE)).revision == 1


async def test_append_only_audit_and_strict_offline_verification(session):
    router = cutover.SqlCutoverRouter(session)
    original = await router.set_entry(entry())
    request = dict(SCOPE, surface="gateway_mcp_a2a")
    ok = await router.resolve_route(**request)
    blocked = await router.resolve_route(**request, unmapped_filters=["confidential_field"])
    before = {row.event_id: row.body for row in await session.scalars(select(TallyAuditEvent))}
    assert len(before) == 3
    rollback = await cutover.rollback_cutover_route(session, ADMIN, SCOPE)
    legacy = await cutover.resolve_cutover_route(session, ADMIN, request)
    events = (await session.scalars(select(TallyAuditEvent).execution_options(populate_existing=True))).all()
    assert len(events) == 5
    assert {row.event_id: row.body for row in events if row.event_id in before} == before
    for row in events:
        item = AuditMetricEvent.model_validate(row.body)
        assert item.event_digest == row.event_digest == compute_audit_event_digest(row.body)
        assert item.category == "cutover" and row.category == "cutover"
        assert item.rows_count == item.queries_count == item.model_calls_count == 0
        assert "confidential_field" not in json.dumps(row.body)
        allowed_keys = {"writer_authority", "revision", "purpose"}
        if item.action == "set_cutover_route":
            assert item.outcome == "succeeded" and set(item.metadata) == allowed_keys | {"entry_digest"}
        else:
            assert item.action == "resolve_cutover_route" and set(item.metadata) == allowed_keys | {"decision_digest"}
    assert [e.body["refusal_code"] for e in events if e.outcome == "refused"] == ["unmapped_filter_dropped"]
    entries = [original.wire(), rollback]
    decisions = [ok.wire(), blocked.wire(), legacy]
    with patch.object(Engine, "connect", side_effect=AssertionError("offline verification opened a connection")):
        assert cutover.verify_cutover_receipts_offline(entries, decisions)
        assert not cutover.verify_cutover_receipts_offline([dict(rollback, release_id="altered")], decisions)
        assert not cutover.verify_cutover_receipts_offline(entries, [dict(legacy, registry_revision=1)])
        assert not cutover.verify_cutover_receipts_offline(entries, [dict(ok.wire(), decision_digest="0" * 64)])
        assert not cutover.verify_cutover_receipts_offline(entries, [dict(
            blocked.wire(), refusal=dict(blocked.refusal.wire(), unmapped_filters=["other"]))])


def test_strict_harness_filter_mapping_requires_opt_out_and_recognizes_aliases():
    metric = SimpleNamespace(dimensions=[dict(key="axis", column="a.column_id", label="Label", entity_key="entity")],
                             sql_template="SELECT a.column_id FROM a JOIN b ON a.column_id = b.other_id")
    with pytest.raises(ValueError, match="unmapped_filter_dropped.*unknown"):
        extract_scope_filters_for_metric(metric=metric, explicit_filters={"unknown": "x"})
    for alias in ("AXIS", " a.column_id ", "column_id", "Label", "entity", "b.other_id"):
        assert find_unmapped_explicit_filters(metric, {alias: "v"}) == []
        assert extract_scope_filters_for_metric(metric=metric, explicit_filters={alias: "v"},
                                                strict_explicit_filters=True)[0] == {"axis": "v"}
    filters = {"Zulu": "hidden", "alpha": "private", "axis": "one"}
    assert find_unmapped_explicit_filters(metric, filters) == ["Zulu", "alpha"]
    assert extract_scope_filters_for_metric(metric=metric, explicit_filters=filters,
                                            strict_explicit_filters=False)[0] == {"axis": "one"}
    for candidate in (metric, SimpleNamespace(dimensions=[])):
        with pytest.raises(ValueError, match="unmapped_filter_dropped") as exc:
            extract_scope_filters_for_metric(metric=candidate, explicit_filters=filters)
        assert "Zulu" in str(exc.value) and "alpha" in str(exc.value) and "hidden" not in str(exc.value)


async def test_direct_harness_attribution_rejects_unmapped_filters_before_q1():
    metric = SimpleNamespace(key="measure", source_id="source", default_time_grain="day", dimensions=[])
    source = SimpleNamespace(name="source", kind="sqlite")
    ontology = SimpleNamespace(metrics_by_key={metric.key: metric}, sources_by_id={"source": source}, entities_by_key={})
    ctx = SimpleNamespace(mode="governed", config=HarnessConfig())
    with patch.object(attribution, "build_attribution_ontology", return_value=ontology), patch.object(
        attribution, "_build_analysis_callers", return_value={}
    ), patch("app.data.semantic_metrics.compile_metric_sql", return_value=("SELECT 1", None)) as compile_sql, patch.object(
        attribution, "execute_and_record_query", side_effect=AssertionError("Q1 reached")
    ) as query:
        with pytest.raises(ValueError, match="unmapped_filter_dropped.*unknown"):
            await attribution.run_autonomous_attribution(ctx, metric_key=metric.key, filters={"unknown": "x"})
        compile_sql.assert_not_called()
        query.assert_not_awaited()


@pytest.mark.parametrize("paused,code", [(False, "cutover_active"), (True, "release_unavailable")])
async def test_unscoped_chat_finds_nondefault_attribution_writer_before_q1(session, paused, code):
    metric = SimpleNamespace(key=SCOPE["object_id"], dimensions=[])
    await cutover.set_cutover_route(session, ADMIN, entry(
        tenant_id="default", space_id="default", purpose="attribution", enabled_surfaces=["chat_attribution"],
        writer_authority="legacy", release_id=None).wire())
    await cutover.set_cutover_route(session, ADMIN, entry(
        purpose="attribution", enabled_surfaces=["chat_attribution"]).wire())
    if paused:
        await session.execute(update(TallyHead).values(paused=True))
        await session.commit()
    with patch.object(turn_attribution, "_resolve_candidate_metric_for_turn", return_value=metric), patch.object(
        turn_attribution, "_collect_turn_query_evidence", side_effect=AssertionError("legacy scope lookup")
    ), patch.object(attribution, "run_autonomous_attribution", side_effect=AssertionError("Q1 reached")) as funnel:
        with refused(code):
            await turn_attribution.execute_turn_attribution(session, turn=SimpleNamespace(meta={}))
        funnel.assert_not_awaited()
    audit = await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.outcome == "refused"))
    assert (audit.tenant_id, audit.space_id, audit.body["refusal_code"]) == ("TenantA", "workspace", code)


@pytest.mark.parametrize("other_tenants", [(), ("TenantB", "TenantC")])
async def test_unscoped_chat_rejects_altered_writer_column_before_q1(session, other_tenants):
    metric = SimpleNamespace(key=SCOPE["object_id"], dimensions=[])
    for tenant in (*other_tenants, "TenantA"):
        await cutover.set_cutover_route(session, ADMIN, entry(
            tenant_id=tenant, purpose="attribution", enabled_surfaces=["chat_attribution"]).wire())
    # Leave the sealed body and digest intact, even with other valid writers in the registry.
    await session.execute(update(TallyCutoverRoute).where(
        TallyCutoverRoute.tenant_id == "TenantA"
    ).values(writer_authority="legacy"))
    await session.commit()
    with patch.object(turn_attribution, "_resolve_candidate_metric_for_turn", return_value=metric), patch.object(
        turn_attribution, "_collect_turn_query_evidence", side_effect=AssertionError("legacy scope lookup")
    ), patch.object(attribution, "run_autonomous_attribution", side_effect=AssertionError("Q1 reached")) as funnel:
        with refused("cutover_corrupt", 409):
            await turn_attribution.execute_turn_attribution(session, turn=SimpleNamespace(meta={}))
        funnel.assert_not_awaited()


async def test_unscoped_chat_never_picks_an_arbitrary_owner_to_audit(session):
    scope = dict(surface="chat_attribution", object_id=SCOPE["object_id"], purpose="attribution")
    assert await cutover.enforce_object_cutover_any_scope(session, **scope, p=ADMIN) is None
    for tenant in ("TenantA", "tenanta"):
        await cutover.set_cutover_route(session, ADMIN, entry(
            tenant_id=tenant, purpose="attribution", enabled_surfaces=["chat_attribution"]).wire())
    with refused("cutover_active"):
        await cutover.enforce_object_cutover_any_scope(session, **scope, p=ADMIN)
    assert await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route")) is None
    with refused("cutover_active"):
        await cutover.enforce_object_cutover_any_scope(session, **scope, p=ADMIN,
                                                       tenant_id="TenantA", space_id="workspace")
    audit = await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route"))
    assert audit.tenant_id == "TenantA" and audit.space_id == "workspace"


async def test_chat_and_harness_refuse_the_legacy_funnel_before_any_business_read(session):
    metric = SimpleNamespace(key="measure", dimensions=[dict(key="axis", column="a.id")])
    scope = dict(tenant_id="default", space_id="default", object_id=metric.key, purpose="attribution")
    await session.execute(update(TallyRelease).values(space_id="default"))
    await cutover.set_cutover_route(session, ADMIN, entry(
        **scope, enabled_surfaces=["chat_attribution", "harness_diagnostics"]).wire())
    with patch.object(turn_attribution, "_resolve_candidate_metric_for_turn", return_value=metric), patch.object(
        turn_attribution, "_collect_turn_query_evidence", side_effect=AssertionError("legacy scope lookup")
    ), patch("agentlab_harness.attribution.run_autonomous_attribution", new_callable=AsyncMock) as funnel:
        with pytest.raises(Refusal) as exc:
            await turn_attribution.execute_turn_attribution(session, turn=object(), filters={"unknown": "private"})
        assert exc.value.code == "unmapped_filter_dropped"
        assert exc.value.details == {"fallback_blocked": True, "unmapped_filters": ["unknown"]}
        audit = await session.scalar(select(TallyAuditEvent).where(TallyAuditEvent.outcome == "refused"))
        assert audit.body["refusal_code"] == "unmapped_filter_dropped" and "unknown" not in json.dumps(audit.body)
        with refused("cutover_active"):
            await turn_attribution.execute_turn_attribution(session, turn=object(), filters={"axis": "one"})
        with refused("cutover_active"):
            await cutover.enforce_surface_cutover(session, **scope, surface="harness_diagnostics",
                                                   expected_authority="legacy")
        funnel.assert_not_awaited()


async def sealed_bytes(s):
    return (await s.execute(select(TallyRecord.id, cast(TallyRecord.body, LargeBinary),
                                   TallyRecord.fingerprint).order_by(TallyRecord.id))).all()


class RollbackReplay(phase2.PhaseTwoFixture):
    async def test_real_v2_records_and_every_offline_result_are_identical_after_rollback(self):
        await self.setup_sources(immutable=True)
        rel = await self.publish(phase2.proposal())
        scope = dict(SCOPE, space_id=rel.row.space_id, object_id=rel.row.object_id)
        request = dict(scope, surface="gateway_mcp_a2a")
        initial = await cutover.set_cutover_route(self.s, self.actor, dict(
            scope, enabled_surfaces=["gateway_mcp_a2a"], writer_authority="tsm2", release_id=rel.row.id))
        first = await cutover.resolve_cutover_route(self.s, self.actor, request)
        assert first["allowed"] and first["release_id"] == rel.row.id
        for instant in (phase2.BEFORE, phase2.AFTER):
            q = ExecutionRequestV2(release_id=rel.row.id, period=phase2.WINDOW, as_of=instant)
            plan = await service.plan_v2(self.s, self.actor, q)
            await service.execute_v2(self.s, self.actor, q, key=new_id(), plan_id=plan["plan_id"])
        before = await sealed_bytes(self.s)
        assert len(before) >= 2 and all(isinstance(body, bytes) for _, body, _ in before)

        def no_record_write(conn, cursor, statement, parameters, context, executemany):
            if "tally_records" in statement.lower():
                assert statement.lstrip().upper().startswith("SELECT")

        with offline(self.s):
            verified = {uid: await service.verify_v2(self.s, self.actor, uid) for uid, _, _ in before}
            assert all(value["verified"] for value in verified.values())
            event.listen(self.s.get_bind(), "before_cursor_execute", no_record_write)
            try:
                with refused("cutover_revision_conflict"):
                    await cutover.rollback_cutover_route(self.s, self.actor, dict(scope, expected_revision=3))
                rollback = await cutover.rollback_cutover_route(self.s, self.actor, dict(scope, expected_revision=1))
                with refused("cutover_revision_conflict"):
                    await cutover.rollback_cutover_route(self.s, self.actor, scope)
            finally:
                event.remove(self.s.get_bind(), "before_cursor_execute", no_record_write)
            assert rollback["entry_id"] == initial["entry_id"] and rollback["rollback_routing_only"]
            assert rollback["revision"] == 2 and rollback["previous_authority"] == "tsm2"
            assert rollback["writer_authority"] == "legacy" and rollback["release_id"] is None
            after = await cutover.resolve_cutover_route(self.s, self.actor, request)
            assert after["allowed"] and after["resolved_authority"] == "legacy" and after["registry_revision"] == 2
            assert cutover.verify_cutover_receipts_offline([initial, rollback], [first, after])
            assert await sealed_bytes(self.s) == before
            for uid in verified:
                assert await service.verify_v2(self.s, self.actor, uid) == verified[uid]


class SurfaceHost(unittest.IsolatedAsyncioTestCase):
    request = fixtures.Offline.request
    transport = fixtures.Offline.transport
    approved = signed.SignedHost.approved
    unrelated_upload = signed.SignedHost.unrelated_upload

    async def asyncSetUp(self):
        await fixtures.Offline.asyncSetUp(self)
        # The default compiler only grants workflow use. Grant report and monitor before review and publication.
        compile_rule = graph.compile_rule

        def approved_uses(*args, **kwargs):
            definition = compile_rule(*args, **kwargs)
            definition.binding.uses.extend(["monitor", "report"])
            return definition

        self.enterContext(patch.object(graph, "compile_rule", approved_uses))
        self.enterContext(patch.object(trials, "compile_rule", approved_uses))
        with self.transport(fixtures.proposed()):
            study = await learning.begin(self.s, self.actor, self.request())
        rel, _, _ = await signed.SignedHost.publish(self, study, "L3")
        self.scope = dict(SCOPE, space_id=rel.row.space_id, object_id=rel.row.object_id)
        self.query = service.Request(release_id=rel.row.id, period=dict(start="2026-01-01", end="2026-01-02"),
                                     operations=["C01"])
        self.actor_token = deps.set_principal(self.actor)
        self.addCleanup(deps.reset_principal, self.actor_token)

    async def enable(self, purpose, surface, prior=None):
        return await cutover.set_cutover_route(self.s, self.actor, dict(
            self.scope, purpose=purpose, enabled_surfaces=[surface], writer_authority="tsm2",
            release_id=self.query.release_id, **(dict(entry_id=prior["entry_id"], previous_authority="tsm2",
                                                       revision=prior["revision"] + 1) if prior else {})))

    async def test_gateway_rechecks_authority_release_and_audience_before_dispatch(self):
        plan = await gateway.invoke(self.s, self.actor, "plan", self.query.wire())
        assert await self.s.scalar(select(TallyAuditEvent)) is None
        active = await self.enable("gateway", "gateway_mcp_a2a")
        assert await gateway.plan(self.s, self.actor, self.query) == plan
        opts = dict(request=self.query.wire(), plan_id=plan["plan_id"], key=new_id())
        result = await gateway.invoke(self.s, self.actor, "execute", opts)
        assert (await gateway.verify(self.s, self.actor, result["id"]))["verified"]
        self.s.add(TallyRelease(id="alternate", family="other", version=1, actor="local", actor_id="other",
                                space_id=self.scope["space_id"], object_id=self.scope["object_id"],
                                binding_key="alternate", draft_id="unused", manifest={}, fingerprint=digest({})))
        await self.s.commit()
        with refused("cutover_active"):
            await gateway.plan(self.s, self.actor, self.query.model_copy(update={"release_id": "alternate"}))
        reader = User(username="other", role="user", kind="person")
        self.s.add(reader)
        await self.s.commit()
        outsider = await access.resolve_person(self.s, uid=reader.id)
        with refused("unauthorized_cutover_object", 403):
            await gateway.invoke(self.s, outsider, "plan", self.query.wire())
        assert not await cutover.list_cutover_routes(self.s, outsider)
        with offline(self.s):
            await self.enable("gateway", "weekly_report", active)
            with refused("cutover_active"):
                await gateway.invoke(self.s, self.actor, "plan", self.query.wire())
            with refused("cutover_active"):
                await gateway.invoke(self.s, self.actor, "execute", opts)

    async def test_unregistered_workflow_and_monitor_keep_the_original_paths(self):
        node = SimpleNamespace(id="query", type="tally", config={"task": Task(request=self.query).wire()})
        binding = await canvas.bind_run(self.s, SimpleNamespace(nodes=[node]), self.actor.username, {}, {})
        assert binding["nodes"]["query"]["release"] == self.query.release_id
        rule = monitor.Rule(name="watch", request=self.query, threshold="1")
        approval = await monitor.preview(self.s, self.actor, rule)
        req = monitor.Registration(rule=rule, approval_id=approval["approval_id"], key=new_id())
        first = await monitor.register(self.s, self.actor, req)
        second = await monitor.register(self.s, self.actor, req.model_copy(update={"key": new_id()}))
        assert first["id"] != second["id"]
        assert await self.s.scalar(select(TallyAuditEvent)) is None

    async def test_workspace_policy_revocation_blocks_host_surfaces_without_foreign_audit(self):
        for surface, purpose in SURFACES:
            if surface != "harness_diagnostics":
                await self.enable(purpose, surface)
        policy = seal_tenant_policy(tenant_id=self.scope["tenant_id"], space_id=self.scope["space_id"],
                                    allowed_actor_ids=["other"])
        self.s.add(TallyTenantPolicy(tenant_id=policy.tenant_id, space_id=policy.space_id, revision=1,
                                     actor_id="other", body=policy.wire(), policy_digest=policy.policy_digest))
        await self.s.commit()
        node = SimpleNamespace(id="query", type="tally", config={"task": Task(request=self.query).wire()})
        metric = SimpleNamespace(key=self.scope["object_id"], dimensions=[])
        with refused("unauthorized_cutover_object", 403):
            await cutover.enforce_surface_cutover(self.s, **self.scope, surface="gateway_mcp_a2a", actor_id="other")
        with refused("unauthorized_cutover_object", 403):
            await gateway.plan(self.s, self.actor, self.query)
        with refused("unauthorized_cutover_object", 403):
            await canvas.bind_run(self.s, SimpleNamespace(nodes=[node]), self.actor.username, {}, {})
        with refused("unauthorized_cutover_object", 403):
            await monitor.preview(self.s, self.actor, monitor.Rule(name="watch", request=self.query, threshold="1"))
        with patch.object(turn_attribution, "_resolve_candidate_metric_for_turn", return_value=metric):
            with refused("unauthorized_cutover_object", 403):
                await turn_attribution.execute_turn_attribution(self.s, turn=SimpleNamespace(meta={}))
        assert await self.s.scalar(select(TallyAuditEvent).where(TallyAuditEvent.action == "resolve_cutover_route")) is None

    async def test_canvas_bind_execution_weekly_report_and_sealed_workflow_across_rollback(self):
        query = Task(request=self.query)
        report = Task(action="report", sources=["query"])
        spec = SimpleNamespace(nodes=[SimpleNamespace(id=key, type="tally", config={"task": task.wire()})
                                      for key, task in (("query", query), ("report", report))])
        disabled = await self.enable("workflow", "weekly_report")
        with refused("cutover_active"):
            await canvas.bind_run(self.s, spec, self.actor.username, {}, {})
        await self.enable("workflow", "canvas_workflow", disabled)
        disabled = await self.enable("report", "canvas_workflow")
        with refused("cutover_active"):
            await canvas.bind_run(self.s, spec, self.actor.username, {}, {})
        active = await self.enable("report", "weekly_report", disabled)
        context = await canvas.bind_run(self.s, spec, self.actor.username, {}, {})
        parent = Run(started_by=self.actor.username, status="running", options={"tally": context})
        self.s.add(parent)
        await self.s.commit()
        output, receipt = await canvas.run(self.s, query, context=context, state={}, run_id=parent.id, node="query")
        uid = output["record_id"]
        assert uid == receipt["result"] and uid in receipt["records"]
        before = await sealed_bytes(self.s)
        await self.enable("report", "canvas_workflow", active)
        with refused("cutover_active"):
            await canvas.run(self.s, report, context=context, state={"nodes": {"query": output}},
                             run_id=parent.id, node="report")
        with offline(self.s):
            verified = await service.verify(self.s, self.actor, uid, active_run=parent.id)
            await cutover.rollback_cutover_route(self.s, self.actor, dict(self.scope, purpose="workflow"))
            with refused("cutover_active"):
                await canvas.run(self.s, query, context=context, state={}, run_id=parent.id, node="query")
            from app.engine.context import NodeError
            from app.engine.nodes import tally
            from app.engine.runner import RUN_OPTIONS_KEY

            run = SimpleNamespace(extra={RUN_OPTIONS_KEY: {"tally": context}}, run_id=parent.id, global_id=str)
            ctx = SimpleNamespace(config={"task": query.wire()}, node=spec.nodes[0], run=run)
            with patch.object(tally, "SessionLocal", async_sessionmaker(self.s.bind, expire_on_commit=False)):
                with pytest.raises(NodeError, match="cutover_active"):
                    await tally.run_tally({}, ctx)
            assert await sealed_bytes(self.s) == before
            assert await service.verify(self.s, self.actor, uid, active_run=parent.id) == verified

    async def test_watch_idempotency_duplicate_and_dispatch_time_refusal(self):
        rule = monitor.Rule(name="watch", request=self.query, threshold="1")
        approval = await monitor.preview(self.s, self.actor, rule)
        req = monitor.Registration(rule=rule, approval_id=approval["approval_id"], key=new_id())
        disabled = await self.enable("monitor", "weekly_report")
        with patch.object(service, "prepare", side_effect=AssertionError("preview planned a disabled watch")):
            with refused("cutover_active"):
                await monitor.preview(self.s, self.actor, rule)
        with refused("cutover_active"):
            await monitor.register(self.s, self.actor, req)
        active = await self.enable("monitor", "monitoring_watch", disabled)
        watch = await monitor.register(self.s, self.actor, req)
        assert await monitor.register(self.s, self.actor, req) == watch
        with refused("duplicate_watch"):
            await monitor.register(self.s, self.actor, req.model_copy(update={"key": new_id()}))
        before = await sealed_bytes(self.s)
        await self.enable("monitor", "weekly_report", active)
        with patch.object(monitor, "SessionLocal", async_sessionmaker(self.s.bind, expire_on_commit=False)):
            result = await monitor.run_one(watch["id"], watch["revision"])
            assert result["status"] == "blocked"
            assert await monitor.run_one(watch["id"], watch["revision"]) is None
        window = await self.s.scalar(select(TallyWindow).where(TallyWindow.watch_id == watch["id"]))
        assert window.decision["code"] == "cutover_active" and window.decision["fallback_blocked"]
        assert window.record_id is None and await sealed_bytes(self.s) == before

    async def test_watch_dispatch_rejects_changed_window_filters_and_allows_the_approved_request(self):
        await self.enable("monitor", "monitoring_watch")
        sessions = async_sessionmaker(self.s.bind, expire_on_commit=False)
        for altered in (True, False):
            rule = monitor.Rule(name="watch", request=self.query, threshold="1" if altered else "2")
            approval = await monitor.preview(self.s, self.actor, rule)
            watch = await monitor.register(self.s, self.actor, monitor.Registration(
                rule=rule, approval_id=approval["approval_id"], key=new_id()))
            if altered:
                _, window, _, _ = await monitor.claim_window(self.s, watch["id"], watch["revision"], utcnow())
                window.request = dict(window.request, filters=[dict(dimension="axis", members=["other"])])
                window.expires_at = utcnow()
                await self.s.commit()
            with patch.object(monitor, "SessionLocal", sessions):
                result = await monitor.run_one(watch["id"], watch["revision"])
            window = await self.s.scalar(select(TallyWindow).where(
                TallyWindow.watch_id == watch["id"]).execution_options(populate_existing=True))
            if altered:
                assert result["status"] == "blocked" and window.record_id is None
                assert window.decision["code"] == "scope_changed" and window.decision["fallback_blocked"]
            else:
                assert result["status"] == "complete" and window.record_id
                assert (await service.verify(self.s, self.actor, window.record_id))["verified"]
