"""Phase 4 from consented HTTP requests through live probes to offline replay.

SQLite is always exercised. TALLY_P2_POSTGRES_URL and TALLY_P2_MYSQL_URL
add the dedicated writable databases used by the Phase 2 and 3 suites.
Model HTTP is intercepted. Failure cases also interrupt the specific operation under test.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
import tarfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from app.core.config import settings
from app.core.crypto import encrypt
from app.data import engine
from app.db.base import new_id
from app.db.models import DataSource, User
from app.db.models_tally import (
    TallyAction,
    TallyAmendmentProposal,
    TallyDependencyEdge,
    TallyEvent,
    TallyHead,
    TallyMaterial,
    TallyRecord,
)
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    access,
    agent,
    learn_completeness,
    learn_signing,
    learning,
    records,
    service,
    trials,
)
from app.tally.host.investigate_agent import AutonomousInvestigationAgent
from app.tally.host.investigation_v4 import InvestigationRequestV4
from app.tally.tae.investigation_v4 import InvestigationPlannerV4, build_model_step
from app.tally.tse.executor_v2 import PlanExecutor
from app.tally.tse.log_connector import ReadOnlyLogConnector
from app.tally.tsm import graph
from app.tally.v2_contracts import INVESTIGATION_EDITION_V4, KnowledgeDiffPreview
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests import test_tally_p2_host_bitemporal_ui as phase2
from tests import test_tally_p3_e2e_integration as phase3
from tests import test_tally_p4_host_api_ui as host
from tests import test_tally_p4_investigate_agent as models
from tests.test_tally_learning_runtime import task as task  # noqa: PLC0414
from tests.test_tally_p2_e2e_integration import post, register_tables
from tests.test_tally_p2_tse_temporal_multifact import db as db  # noqa: PLC0414
from tests.test_tally_p3_native_tools import call
from tests.test_tally_v2_w1_protocol import completion

ROOT = host.ROOT
CONDITIONS = ("obligation", "visibility", "closed_watermark", "detection_capability")


@pytest.fixture
async def case(task, db, tmp_path, monkeypatch):
    """Use the signed-release helpers with a separate, reflected live source for both logs."""
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    t = host.InvestigationHost()
    t.s, t.provider = task.s, task.prov
    user = User(username="investigator", role="admin", kind="person")
    t.s.add(user)
    await t.s.commit()
    t.actor = await access.resolve_person(t.s, uid=user.id)
    # At the original cutoff A is genuinely empty, including neutral events.
    # B's event must never enter A's receipt. The second A cutoff admits a late hit.
    start = db.stamp("2026-01-01 00:00:00")
    end = db.stamp("2026-01-02 00:00:00")
    late = db.stamp("2026-01-03 00:00:00")
    columns = """(private_event VARCHAR(40), private_subject VARCHAR(40), private_state VARCHAR(40),
                 private_start {clock}, private_end {clock}, private_seen {clock})"""
    await db.execute(
        "CREATE TABLE {returns} " + columns,
        "CREATE TABLE {returns_n} " + columns,
        f"INSERT INTO {{returns}} VALUES ('late-event','unit-1','hit_A',{start},{end},{late})",
        f"INSERT INTO {{returns_n}} VALUES ('hidden-event','unit-1','hit_B',{start},{end},{end})",
    )
    a, b = await register_tables(t.s, db, "returns", "returns_n")
    t.source_id = a.source_id
    t.tables = {"log_A": a.table, "log_B": b.table}
    source = await t.s.get(DataSource, t.source_id)
    catalog = deepcopy(source.schema_cache)
    for table in t.tables.values():
        catalog["tables"][table]["watermark_utc"] = host.KNOWN
    source.schema_cache = catalog
    await t.s.commit()
    try:
        async with phase3.api_client(t.s, t.actor) as client:
            client.base_url = "http://test/api/tally/"
            t.client = client
            yield t
    finally:
        await engine.engines.invalidate(t.source_id, broadcast=False)


@pytest.fixture
async def signed(case, monkeypatch):
    # Grant C09 and reports at compilation, before trial and both reviews.
    monkeypatch.setattr(learn_completeness, "graph_for", host.approved_graph)
    await case.setup_sources(immutable=True)
    case.release = await case.publish(phase2.proposal(), readers=[case.actor.username])
    return case


def request(t, **changes):
    body = t.request_v4(**changes)
    for key, binding in body["bindings"].items():
        binding["table"] = t.tables[key]
    return body


async def consented(t, monkeypatch, model=models.DEEPSEEK, hint="none", *, answers=None, **changes):
    """Keep provider resolution and consent checks real. Intercept only the outgoing POST."""
    local = model == models.QWEN
    provider = t.provider
    provider.default_model = model
    provider.base_url = "http://127.0.0.1:1234/v1" if local else "https://model.invalid/v1"
    provider.extra = {"reasoning_hint": hint}
    provider.api_key = None if local else encrypt(models.KEY)
    await t.s.commit()
    await t.s.refresh(provider)
    consent = {"provider": provider.id, "destination": agent.destination(provider), "approved": True}
    anomaly = dict(models.ANOMALY, window_start=host.START, window_end=host.END)
    body = request(t, hypotheses=[], consent=consent, anomaly=anomaly, **changes)
    replies = iter(answers or [models.proposals(), models.SELECT_A, models.SELECT_B])
    calls = []

    async def intercept(transport, outgoing):
        assert outgoing.method == "POST" and str(outgoing.url) == provider.base_url + "/chat/completions"
        if local:
            assert "authorization" not in outgoing.headers
        else:
            assert outgoing.headers["authorization"] == "Bearer " + models.KEY
        payload = json.loads(outgoing.content)
        assert payload["model"] == model and payload["tool_choice"] == "required"
        assert "thinking" not in payload
        if hint == "enable_thinking":
            assert payload["enable_thinking"] is False
        else:
            assert "enable_thinking" not in payload
        for value in (*t.tables.values(), t.source_id, "private_", "hidden-event", "late-event", models.KEY):
            assert value not in outgoing.content.decode()
        tool = payload["tools"][0]["function"]["name"]
        context = json.loads(payload["messages"][1]["content"])
        calls.append((tool, context, digest(payload)))
        answer = next(replies, None)
        assert answer is not None, "Unexpected model HTTP request"
        reply = completion(
            call(tool, answer(context) if callable(answer) else answer),
            model,
            reasoning="private_trace" if hint != "none" else None,
        )
        return httpx.Response(200, json=reply, request=outgoing)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    return body, calls


def assert_model_steps(plan, receipts, cutoff):
    steps = [s for s in plan.steps if s.action_kind == "llm_propose"]
    assert len(steps) == len(receipts) == plan.consumed.model_calls_used
    for step, receipt in zip(steps, receipts, strict=True):
        assert step == build_model_step(
            step_index=step.step_index,
            round_number=step.round_number,
            target_hypothesis_ids=step.target_hypothesis_ids,
            known_at=cutoff,
            receipt=receipt,
        )


async def replay(t, result):
    """Verify with the real route and recheck the complete, private envelope independently."""
    uid = result["id"]
    with phase3.offline(t.s):
        check = await t.post(f"{ROOT}/{uid}/verify")
        assert check["verified"] and check["scope"] == "offline" and check["edition"] == INVESTIGATION_EDITION_V4
        assert check["envelope_digest"] == result["investigation"]["envelope_digest"]
        record = await t.s.get(TallyRecord, uid, populate_existing=True)
        assert record.fingerprint == result["fingerprint"] == digest(record.body)
        material = (await t.s.get(TallyMaterial, uid, populate_existing=True)).content
        wire = deepcopy(record.body["investigation"])
        for probe in wire["probes"]:
            probe["events"] = material["events"][probe["probe_id"]]
        plan = InvestigationPlannerV4.verify_envelope_offline(wire)
        assert plan.wire() == wire
        receipts = material["model_call_receipts"]
        root = await t.s.get(TallyRecord, plan.investigation_id)
        assert_model_steps(plan, receipts, datetime.fromisoformat(root.body["investigation"]["known_at"]))
        return plan, receipts


@pytest.mark.parametrize(
    "model,hint",
    [
        (models.DEEPSEEK, "enable_thinking"),
        (models.DEEPSEEK, "none"),
        (models.QWEN, "none"),
    ],
)
async def test_autonomous_redirect_and_reader_replay(signed, db, monkeypatch, model, hint):
    t = signed
    body, calls = await consented(t, monkeypatch, model, hint, budget={"max_model_calls": 3, "max_rounds": 2})
    with phase3.business_connections(t.s) as opened:
        result = await t.post(ROOT, **body)
    assert opened and set(opened) == {db.engine.dialect.name}
    assert [name for name, _, _ in calls] == ["propose_hypotheses", "choose_next_step", "choose_next_step"]
    assert [c["menu"][0]["prediction_id"] for _, c, _ in calls[1:]] == ["P_A", "P_B"]
    assert calls[2][1]["observations"] == [{"hypothesis_id": "H_A", "status": "refuted", "direction": "refuted"}]
    with phase3.offline(t.s):
        assert await t.post(ROOT, **body) == result
    plan, receipts = await replay(t, result)
    assert len(calls) == len(receipts) == 3
    assert [r["request_digest"] for r in receipts] == [checksum for _, _, checksum in calls]
    assert all(r["status"] == "ok" and r["model"] == model and r["reasoning_hint"] == hint for r in receipts)
    assert all(r["has_reasoning"] == (hint == "enable_thinking") for r in receipts)
    assert "private_trace" not in json.dumps(receipts) and models.KEY not in json.dumps(receipts)
    assert [(s.round_number, s.action_kind) for s in plan.steps] == [
        (1, "llm_propose"),
        (1, "llm_propose"),
        (1, "log_probe"),
        (2, "llm_propose"),
        (2, "log_probe"),
    ]
    a, b = plan.probes
    assert a.binding_id == "log_A" and not a.events and a.coverage_proof.scanned_rows == 0
    assert a.coverage_proof.absent_refutation_allowed and not a.coverage_proof.truncated
    assert all(getattr(a.coverage_proof, key + "_proven") for key in CONDITIONS)
    (redirect,) = plan.redirects
    assert (redirect.at_round, redirect.from_hypothesis_id, redirect.to_hypothesis_id) == (1, "H_A", "H_B")
    assert redirect.trigger_evidence_direction == "refuted" and redirect.trigger_prediction_id == "P_A"
    assert redirect.trigger_coverage_proof_id == a.coverage_proof.proof_id
    assert b.binding_id == "log_B" and b.support_count == 1 and b.events[0].event_id == "hidden-event"
    assert [h.status for h in plan.hypotheses] == ["refuted", "supported"] and plan.stopping_reason == "confirmed"
    assert plan.consumed.rounds_used == plan.consumed.queries_used == 2 and plan.consumed.rows_read == 1
    assert plan.causal_boundary.auto_causal_estimation_blocked and plan.causal_boundary.unknown_mechanisms_retained
    assert not plan.causal_boundary.overlap_minutes_converted_to_share
    # A record is owner-scoped. Keep its owner, revoke builder privileges and resolve a fresh reader.
    user = await t.s.get(User, t.actor.user_id)
    user.role = "user"
    await t.s.commit()
    reader = await access.resolve_person(t.s, uid=user.id)
    assert not reader.at_least("builder")
    with phase3.offline(t.s):
        async with phase3.api_client(t.s, reader) as client:
            path = f"investigations/v4/{result['id']}"
            view = (await client.get(path)).raise_for_status().json()
            assert (await client.post(path + "/verify")).raise_for_status().json()["verified"]
    assert view == result
    t.masked(view)
    for value in (
        *t.tables.values(),
        "log_A",
        "log_B",
        "model_call_receipts",
        "stream_digest",
        b.events[0].coordinate[0],
        b.events[0].stream_digest,
        a.coverage_proof.statement_digest,
    ):
        assert value not in json.dumps(view)
    assert len(calls) == 3


async def assert_private_before_read(t, path, body):
    before = set(await t.s.scalars(select(TallyRecord.id)))
    app_engine = t.s.get_bind()
    reads = []

    def observe(conn, cursor, sql, *args):
        if conn.engine is not app_engine and "SELECT" in sql.upper():
            reads.append(conn.dialect.name)

    event.listen(Engine, "before_cursor_execute", observe)
    try:
        with phase3.offline(t.s):
            response = await t.client.post(path, json=body)
    finally:
        event.remove(Engine, "before_cursor_execute", observe)
    assert (response.status_code, response.json().get("code"), reads) == (422, "private_label", [])
    assert set(await t.s.scalars(select(TallyRecord.id))) == before


async def test_sealed_source_labels_precede_fresh_probes(signed, db, monkeypatch):
    t = signed
    neutral = "CobaltLineQuarantine846"
    start = db.stamp("2026-01-01 00:00:00")
    end = db.stamp("2026-01-02 00:00:00")
    await db.execute(f"INSERT INTO {{returns_n}} VALUES ('neutral-event','unit-1','{neutral}',{start},{end},{end})")
    seed = request(t)
    origin = await t.post(ROOT, **seed)
    plan, _ = await replay(t, origin)
    assert {(e.event_id, e.role, e.status) for e in plan.probes[1].events} == {
        ("hidden-event", "support", "hit_B"),
        ("neutral-event", "neutral", neutral),
    }
    with phase3.offline(t.s):
        other = new_id()
        assert not await records.sealed_source_vocabulary(t.s, {other})
        names = await records.sealed_source_vocabulary(t.s, {other, t.source_id})
        assert {"hidden-event", access.LogStatusLiteral(neutral)} <= names
        assert names.isdisjoint({origin["id"], plan.investigation_id, plan.subject, plan.release_id})
        expiry = (await t.s.get(TallyRecord, origin["id"])).expires_at
        with patch.object(records, "utcnow", return_value=expiry):
            assert not await records.sealed_source_vocabulary(t.s, {t.source_id})

    autonomous, calls = await consented(t, monkeypatch)
    for subject in ("hidden-event", neutral):
        manual = dict(deepcopy(seed), key=new_id(), subject=subject)
        for h in manual["hypotheses"]:
            h["subject"] = subject
            for prediction in h["predictions"]:
                prediction["subject"] = subject
        await assert_private_before_read(t, ROOT, manual)
        anomaly = dict(autonomous["anomaly"], subject=subject)
        await assert_private_before_read(t, ROOT, dict(autonomous, key=new_id(), subject=subject, anomaly=anomaly))
        # Also check the anomaly independently, before the ordinary scope mismatch refusal.
        await assert_private_before_read(t, ROOT, dict(autonomous, key=new_id(), anomaly=anomaly))
    assert not calls

    for label in ("hidden-event", neutral, "case_" + neutral):
        for rounds in (None, 1):
            body = dict(deepcopy(seed), key=new_id())
            if rounds is not None:
                body["rounds"] = rounds
            body["hypotheses"][0]["label"] = label
            await assert_private_before_read(t, ROOT, body)

    for label in ("Scope narrowed", "Exhibit B"):
        body = dict(deepcopy(seed), key=new_id())
        body["bindings"]["log_B"]["window_statuses"] = ["OPEN"]
        body["hypotheses"][0]["label"] = label
        repeat, _ = await replay(t, await t.post(ROOT, **body))
        assert repeat.hypotheses[0].label == label and repeat.stopping_reason == "confirmed"

    # A value first visible at a later cutoff must still fail the post-read check.
    later = dict(deepcopy(seed), key=new_id(), known_at=phase2.AFTER)
    later["hypotheses"][0]["label"] = "late-event"
    with phase3.business_connections(t.s) as opened:
        response = await t.client.post(ROOT, json=later)
    assert opened and response.status_code == 422 and response.json()["code"] == "private_label"


def late_update(rid, summary):
    return dict(
        update_id=new_id(),
        kind="late_arriving_evidence",
        base_release_id=rid,
        target_release_id=rid,
        prior_known_at=host.KNOWN,
        new_known_at=phase2.AFTER,
        preserves_prior_comparison=True,
        triggers_recomputation="hypothesis_update_only",
        summary=summary,
    )


async def test_sealed_source_labels_precede_model_and_update_reads(signed, monkeypatch):
    t = signed
    # The one-round parent never observed B. Only a different live seal knows its event ID.
    parent = await t.post(ROOT, **request(t, rounds=1))
    await replay(t, await t.post(ROOT, **request(t)))
    update = late_update(parent["release_id"], "Check hidden-event")
    await assert_private_before_read(t, f"{ROOT}/{parent['id']}/advance", dict(key=new_id(), material_update=update))

    unsafe = models.proposals()
    unsafe["hypotheses"][0]["label"] = "hidden-event"
    replies = [unsafe] + [models.proposals(), models.SELECT_A, models.SELECT_B] * 2
    body, calls = await consented(t, monkeypatch, answers=replies)
    for changes in ({"metric_name": "hidden-event"}, {"public_labels": ["hidden-event"]}):
        anomaly = dict(body["anomaly"], **changes)
        await assert_private_before_read(t, ROOT, dict(body, key=new_id(), anomaly=anomaly))
    assert not calls
    await assert_private_before_read(t, ROOT, body)
    assert [name for name, _, _ in calls] == ["propose_hypotheses"]
    for _ in range(2):
        result = await t.post(ROOT, **dict(body, key=new_id()))
        plan, receipts = await replay(t, result)
        assert plan.stopping_reason == "confirmed" and len(receipts) == 3


@pytest.mark.parametrize("fault", ["content_hash", "bindings_list", "source_id_list", "vector_list"])
async def test_corrupt_seal_only_blocks_its_own_sources(signed, db, fault):
    t = signed
    await db.execute("CREATE TABLE {capacity} AS SELECT * FROM {returns_n}")
    (other,) = await register_tables(t.s, db, "capacity")
    foreign = request(t, rounds=1)
    for binding in foreign["bindings"].values():
        binding.update(source_id=other.source_id, source_origin_id="other_origin", table=other.table)
    try:
        origin = await t.post(ROOT, **foreign)
    finally:
        await engine.engines.invalidate(other.source_id, broadcast=False)
    material = await t.s.get(TallyMaterial, origin["id"])
    if fault == "content_hash":
        material.content_hash = "0" * 64
    elif fault == "bindings_list":
        material.content = dict(material.content, bindings=list(material.content["bindings"].values()))
    elif fault == "source_id_list":
        damaged = deepcopy(material.content)
        damaged["bindings"]["log_A"]["source_id"] = [other.source_id]
        material.content = damaged
    else:
        record = await t.s.get(TallyRecord, origin["id"])
        record.body = dict(record.body, vector=[{}])
    await t.s.commit()

    # The release, subject and binding names are shared, but the log sources are disjoint.
    parent = await t.post(ROOT, **request(t, rounds=1))
    await replay(t, parent)
    path = f"{ROOT}/{parent['id']}/advance"
    update = late_update(parent["release_id"], "Check late evidence")
    advanced = await t.post(path, key=new_id(), material_update=update)
    plan, _ = await replay(t, advanced)
    assert plan.probes[-1].events[0].event_id == "late-event"

    with phase3.offline(t.s):
        response = await t.client.post(ROOT, json=dict(foreign, key=new_id()))
        code = "record_mismatch" if fault == "vector_list" else "evidence_corrupt"
        assert response.status_code == 409 and response.json()["code"] == code

    async def assert_blocked(code):
        await t.s.commit()
        with phase3.offline(t.s):
            response = await t.client.post(ROOT, json=request(t))
            assert response.status_code == 409 and response.json()["code"] == code

    row = await t.s.get(TallyRecord, advanced["id"])
    local = await t.s.get(TallyMaterial, advanced["id"])
    local.content_hash = "0" * 64
    await assert_blocked("evidence_corrupt")

    # Removing either reference must still trigger validation.
    local.content_hash = row.body["material_hash"]
    intact = local.content
    local.content = dict(intact, bindings={})
    await assert_blocked("evidence_corrupt")
    local.content = intact
    row.body = dict(row.body, vector={})
    await assert_blocked("record_mismatch")

    # A coverage proof alone still identifies this source if both other references are damaged.
    local.content = dict(intact, bindings={})
    await assert_blocked("record_mismatch")


async def test_repaired_seed_and_deterministic_resume_keep_each_call_once(signed, monkeypatch):
    t = signed
    body, calls = await consented(
        t,
        monkeypatch,
        answers=[{"hypotheses": []}, models.proposals(), models.SELECT_A],
        budget={"max_model_calls": 3},
    )
    first = await t.post(ROOT, **body)
    partial, receipts = await replay(t, first)
    assert [r["repair"] for r in receipts] == [False, True, False]
    assert receipts[0]["status"] != "ok" and all(r["status"] == "ok" for r in receipts[1:])
    assert partial.stopping_reason is None and len(partial.probes) == len(partial.redirects) == 1
    second = await t.post(f"{ROOT}/{first['id']}/advance", key=new_id())
    complete, resumed = await replay(t, second)
    assert complete.stopping_reason == "confirmed" and complete.steps[:-1] == partial.steps
    assert len(calls) == 3 and resumed == receipts
    record = await t.s.get(TallyRecord, second["id"])
    assert (await t.s.get(TallyAction, record.action_id)).consumed["model_calls"] == 0


@pytest.mark.parametrize("fault", ["read", "missing", "reordered"])
async def test_incomplete_or_misordered_receipts_never_commit(signed, monkeypatch, fault):
    t = signed
    body, calls = await consented(t, monkeypatch)
    if fault == "read":
        # A failed connection charges the runner's attempt but yields no verifiable probe.
        with patch.object(PlanExecutor, "snapshot", side_effect=OSError("unavailable")):
            await denied(t, ROOT, "receipt_mismatch", **body)
        assert len(calls) == 2
    else:
        original = AutonomousInvestigationAgent.agent_trace.fget

        def damaged_trace(runner):
            trace = original(runner)
            receipts = trace["model_call_receipts"]
            if fault == "missing":
                receipts.pop()
            else:
                receipts.reverse()
            return trace

        monkeypatch.setattr(AutonomousInvestigationAgent, "agent_trace", property(damaged_trace))
        await denied(t, ROOT, "model_receipt_mismatch", **body)
        assert len(calls) == 3
    assert not await t.s.scalar(select(TallyRecord.id).where(TallyRecord.kind == "investigation"))


@pytest.mark.parametrize("limit", ["confirmed", "uncovered", "calls", "seed_only"])
async def test_direct_runner_with_production_planner_and_connector(signed, limit):
    t = signed
    allowed = {"seed_only": 1, "calls": 2}.get(limit, 3)
    q = InvestigationRequestV4.model_validate(request(t, budget={"max_model_calls": allowed}))
    runner, calls = models.gateway(models.proposals(), models.SELECT_A, models.SELECT_B)
    hypotheses = await runner.propose_initial_hypotheses(
        anomaly=models.ANOMALY,
        release_id=q.release_id,
        bindings=q.bindings,
        budget=q.budget,
    )
    planner = InvestigationPlannerV4()
    plan = planner.initialize(
        investigation_id=new_id(),
        release_id=q.release_id,
        subject=q.subject,
        window_start=q.window_start,
        window_end=q.window_end,
        known_at=q.known_at,
        budget=q.budget,
        hypotheses=hypotheses,
    )
    source = await t.s.get(DataSource, t.source_id)
    connector = ReadOnlyLogConnector(
        PlanExecutor({source.id: source}, principal=t.actor), watermark_utc=None if limit == "uncovered" else q.known_at
    )
    result = await runner.run_autonomous_loop(plan, planner=planner, connector=connector, bindings=q.bindings)
    with phase3.offline(t.s):
        assert planner.verify_envelope_offline(result.wire()) == result
    assert_model_steps(result, runner.agent_trace["model_call_receipts"], q.known_at)
    assert len(calls) == (2 if limit == "uncovered" else allowed)
    if limit == "confirmed":
        assert len(result.redirects) == 1 and result.stopping_reason == "confirmed"
    else:
        assert result.stopping_reason is None and planner.select_next_action(result) is not None
        assert len(result.probes) == (0 if limit == "seed_only" else 1)
        assert bool(result.redirects) == (limit == "calls")


@pytest.mark.parametrize("missing", [*CONDITIONS, "truncated"])
async def test_absence_requires_complete_coverage(signed, db, monkeypatch, missing):
    t = signed
    body, calls = await consented(t, monkeypatch, answers=[models.proposals(), models.SELECT_A])
    if missing == "truncated":
        start = db.stamp("2026-01-01 00:00:00")
        end = db.stamp("2026-01-02 00:00:00")
        await db.execute(f"""INSERT INTO {{returns}} VALUES
            ('other-1','other','hit_A',{start},{end},{end}), ('other-2','other','hit_A',{start},{end},{end})""")
        body["budget"] = {"max_rows": 1}
    elif missing == "closed_watermark":
        source = await t.s.get(DataSource, t.source_id)
        schema = deepcopy(source.schema_cache)
        del schema["tables"][t.tables["log_A"]]["watermark_utc"]
        source.schema_cache = schema
        await t.s.commit()
    else:
        body["bindings"]["log_A"][missing + "_attested"] = False

    result = await t.post(ROOT, **body)
    plan, receipts = await replay(t, result)
    assert len(receipts) == len(calls) == 2 and not plan.redirects
    (probe,) = plan.probes
    proof = probe.coverage_proof
    assert not probe.events and not proof.absent_refutation_allowed and proof.gaps
    assert proof.truncated == (missing == "truncated")
    failed = {key for key in CONDITIONS if not getattr(proof, key + "_proven")}
    assert failed == ({"visibility", "closed_watermark"} if proof.truncated else {missing})
    if proof.truncated:
        action = await t.s.get(TallyAction, (await t.s.get(TallyRecord, result["id"])).action_id)
        assert action.consumed["rows"] == 2 and plan.consumed.rows_read == 1
    assert plan.hypotheses[0].status == "active"
    assert plan.hypotheses[0].predictions[0].direction == "unobserved"
    assert plan.hypotheses[1].predictions[0].coverage_proof is None


async def denied(t, path, code, **body):
    response = await t.client.post(path, json=body)
    assert response.status_code in {409, 422} and response.json()["code"] == code, response.text


async def test_selective_pause_diff_and_atomic_handoff(case, monkeypatch):
    t = case
    # The scoped compiler grants investigation by default. Include report use
    # in the definition going through trial, dual review and later reconstruction.
    compile_rule = graph.compile_rule

    def with_reports(*args, **kwargs):
        scoped = compile_rule(*args, **kwargs)
        scoped.binding.uses.append("report")
        return scoped

    monkeypatch.setattr(graph, "compile_rule", with_reports)
    monkeypatch.setattr(trials, "compile_rule", with_reports)
    original = await t.scoped_release()
    base = t.release.row.id
    query = {
        "release_id": base,
        "period": phase2.unified.BASE.wire(),
        "operations": ["C01", "C02"],
        "groups": list(t.release.d.program.roles),
    }
    plan = await t.post("plan", **query)
    affected, preserved = [
        (await t.post("execute", request=query, plan_id=plan["plan_id"], key=new_id()))["id"] for _ in range(2)
    ]
    row = await t.s.get(TallyRecord, affected)
    fingerprint = row.fingerprint
    selected = next(c["id"] for c in row.body["analysis"]["claims"] if c["kind"] == "C02")
    points = [affected, preserved]
    report = await t.post("reports", points=points, key=new_id())
    deliver = f"reports/{report['id']}/deliver"
    assert (await t.post(deliver, channel="export"))["delivery"]

    candidates = models.proposals()
    candidates["hypotheses"][1]["origin"] = "definition_defect"

    def cite(context):
        (example,) = context["counterexamples"]
        return {
            "counterexample_ref_id": example["ref_id"],
            "proposed_patch": {"defect_kind": context["defect_kind"], "replacement_rule": "核对事件后再归入对应区域。"},
        }

    body, calls = await consented(
        t,
        monkeypatch,
        answers=[candidates, models.SELECT_A, models.SELECT_B, cite],
        anchor_record_id=affected,
        affected_record_ids=[affected],
        affected_claim_ids=[selected],
        preserved_record_ids=[preserved],
        proposed_patch={"name": "建议汇总值"},
    )
    result = await t.post(ROOT, **body)
    defect, receipts = await replay(t, result)
    assert len(calls) == len(receipts) == 4 and defect.steps[-1].action_kind == "llm_propose"
    assert defect.stopping_reason == "definition_amendment_required"
    (pause,) = defect.claim_pauses
    (draft,) = defect.amendment_proposals
    assert pause.affected_record_ids == [affected] and pause.preserved_record_ids == [preserved]
    assert pause.affected_claim_ids == [selected] and pause.status == "paused"
    assert draft.pause_id == pause.pause_id and draft.counterexample_refs == pause.counterexample_refs
    assert pause.counterexample_refs[0].record_id == defect.probes[-1].probe_id
    assert draft.proposed_patch["replacement_rule"] == "核对事件后再归入对应区域。"

    async def check_scope():
        item = (await t.client.get(f"records/{affected}")).raise_for_status().json()
        assert item["validity"]["remaining"] == ["C01"] and item["validity"]["invalidated"] == ["C02"]
        graph = await records.load(t.s, t.actor, affected)
        await records.ensure_usable(t.s, graph, {"C01"})
        with pytest.raises(Refusal) as caught:
            await records.ensure_usable(t.s, graph, {"C02"})
        assert caught.value.code == "withdrawn"
        await records.ensure_usable(t.s, await records.load(t.s, t.actor, preserved), {"C01", "C02"})
        assert graph[affected].fingerprint == fingerprint

    await check_scope()
    await denied(t, "reports", "claim_paused", points=points, key=new_id())
    await denied(t, deliver, "claim_paused", channel="export")
    kept = await t.post("reports", points=[preserved], key=new_id())
    assert (await t.post(f"reports/{kept['id']}/deliver", channel="export"))["delivery"]

    pid = draft.proposal_id
    path = f"v2/amendments/{pid}"
    before = await t.post(path + "/preview-diff")
    assert not before["has_conflicts"]
    # An independently reviewed local version renames the metric and its grouping.
    changed = deepcopy(original)
    changed.update(name="本地汇总值", axes={"private_region": "本地区域"})
    changed["variants"][0]["quote"] = phase2.MATERIAL
    revision = await t.study(changed, t.release)
    local = await phase2.unified.UnifiedPipeline.publish(
        t,
        revision,
        "L2",
        continuity={key: key for key in t.release.d.program.domains},
    )
    local_id, family = local.row.id, local.row.family
    preview = await t.post(path + "/preview-diff")
    diff = KnowledgeDiffPreview.model_validate(preview)
    assert diff.has_conflicts and diff.base_release_id == base and diff.local_release_id == local_id
    assert diff.invalidated_record_ids == [affected] and diff.preserved_record_ids == [preserved]
    (conflict,) = [c for c in diff.changes if c.change_kind == "conflict"]
    assert (conflict.base_value, conflict.local_value, conflict.proposed_value) == (
        original["name"],
        changed["name"],
        "建议汇总值",
    )
    assert f"glossary.terms.{phase2.unified.REGION}.display_name" in diff.local_exceptions_preserved
    await denied(t, path + "/submit", "stale_diff", approved=True, diff_digest=before["diff_digest"])
    study = await t.post(f"releases/{local_id}/revise")
    uid = study["id"]
    command = {"approved": True, "diff_digest": diff.diff_digest, "study_id": uid}
    # Interrupt the signed save after staged invalidations, then retry the same approval.
    with patch.object(learn_signing, "seal", side_effect=Refusal("interrupted", "写入中断。")):
        await denied(t, path + "/submit", "interrupted", **command)
    assert (await t.s.get(TallyAmendmentProposal, pid, populate_existing=True)).status == "draft_proposal"
    assert not await t.s.scalar(
        select(TallyEvent.id).where(TallyEvent.kind == "submitted_to_study", TallyEvent.subject_id == pid)
    )
    assert not await t.s.scalar(select(TallyDependencyEdge.id).where(TallyDependencyEdge.upstream_id == pid))
    prior = (await t.client.get(f"learning/{uid}")).raise_for_status().json()
    assert prior["revision"] == study["revision"] and "amendment" not in prior

    saved = await t.post(path + "/submit", **command)
    assert saved["status"] == "submitted_to_study" and saved["linked_study_id"] == uid
    next_study = (await t.client.get(f"learning/{uid}")).raise_for_status().json()
    assert next_study["revision"] == prior["revision"] + 1
    attached = next_study["amendment"]
    assert attached["preview"] == preview and attached["record_id"] == result["id"]
    assert attached["proposal"]["proposal_id"] == pid and attached["proposal"]["counterexample_refs"]
    assert (await t.s.get(TallyHead, family, populate_existing=True)).release_id == local_id
    assert (await learning.study(t.s, t.actor, uid)).state["previous"] == local_id
    await denied(t, path + "/submit", "already_submitted", **command)
    await check_scope()
    await replay(t, result)


async def test_partition_late_evidence_then_restatement(signed, monkeypatch):
    t = signed
    rid = t.release.row.id
    query = {
        "release_id": rid,
        "period": phase2.unified.TARGET.wire(),
        "reference_period": phase2.unified.BASE.wire(),
        "as_of": phase2.AFTER,
    }
    anchor = await t.post("v2/execute", request=query, key=new_id())
    comparison = (await t.s.get(TallyRecord, anchor["id"])).body["analysis"]["comparison"]
    assert comparison
    body, calls = await consented(t, monkeypatch, anchor_record_id=anchor["id"])
    first = await t.post(ROOT, **body)
    original, receipts = await replay(t, first)
    assert original.hypotheses[0].predictions[0].direction == "refuted"

    async def advance(parent, kind, mode, *, target=rid, probe=None, **changes):
        material = dict(
            update_id=new_id(),
            kind=kind,
            base_release_id=rid,
            target_release_id=target,
            base_record_id=anchor["id"],
            preserves_prior_comparison=target == rid,
            triggers_recomputation=mode,
            summary="复核新增材料",
            **changes,
        )
        return await t.post(f"{ROOT}/{parent['id']}/advance", key=new_id(), probe_id=probe, material_update=material)

    with phase3.offline(t.s):
        partition = await advance(first, "same_version_partition_completion", "partition_only")
    settled, _ = await replay(t, partition)
    assert settled.consumed == original.consumed and settled.hypotheses == original.hypotheses
    updated = await advance(
        partition,
        "late_arriving_evidence",
        "hypothesis_update_only",
        probe=original.probes[0].probe_id,
        prior_known_at=host.KNOWN,
        new_known_at=phase2.AFTER,
    )
    late, later_receipts = await replay(t, updated)
    assert late.known_at > original.known_at and late.known_at == datetime.fromisoformat(phase2.AFTER)
    assert late.probes[-1].events[0].event_id == "late-event"
    pred = late.hypotheses[0].predictions[0]
    assert pred.direction == "conflicted" and pred.support_refs and pred.refute_refs
    assert late.hypotheses[1] == original.hypotheses[1] and late.probes[:-1] == original.probes
    assert late.steps[:-1] == original.steps and later_receipts == receipts
    current = await t.publish(phase2.proposal(rule=True), t.release)
    with phase3.offline(t.s):
        cross = await advance(updated, "cross_version_restatement", "full_restatement", target=current.row.id)
        final, _ = await replay(t, cross)
        assert final.hypotheses == late.hypotheses and final.consumed == late.consumed
        assert [u.kind for u in final.material_updates] == [
            "same_version_partition_completion",
            "late_arriving_evidence",
            "cross_version_restatement",
        ]
        assert [u.preserves_prior_comparison for u in final.material_updates] == [True, True, False]
        for record in (first, partition, updated, cross):
            row = await t.s.get(TallyRecord, record["id"], populate_existing=True)
            assert row.body["comparison_digest"] == digest(comparison)
        assert (await replay(t, first))[0] == original
        assert (await t.post(f"v2/records/{anchor['id']}/verify"))["verified"]
    assert len(calls) == 3


async def test_templates_rank_only_matching_candidates_without_prior_conclusions(signed):
    t = signed
    prior = await t.post(ROOT, **request(t))
    assert prior["investigation"]["hypotheses"][1]["status"] == "supported"
    path = "v2/mechanisms"
    conditions = ["时间一致", "对象一致"]
    for name, required in (("broad", conditions[:1]), ("specific", conditions)):
        template = await t.post(
            path,
            template_id=name,
            name="独立事件核验",
            applicable_metric_kinds=["amount"],
            preconditions=required,
            discriminating_predictions=["出现对应事件"],
            failure_conditions=["缺少预期事件"],
            origin_investigation_id=prior["id"],
        )
        assert template["approved_by"] == t.actor.user_id
        assert template["never_default_conclusion"] and template["sanitized_no_client_facts"]

    async def matches(kind, active):
        response = await t.client.get(path, params={"metric_kind": kind, "active_preconditions": active})
        items = response.raise_for_status().json()["templates"]
        assert all("origin_investigation_id" not in item and "approved_by" not in item for item in items)
        return [item["template_id"] for item in items]

    with phase3.offline(t.s):
        assert await matches("ratio", conditions) == await matches("amount", []) == []
        assert await matches("amount", conditions[:1]) == ["broad"]
        assert await matches("amount", conditions) == ["specific", "broad"]
        body = request(t, metric_kind="amount", active_preconditions=conditions[:1])
        candidate = body["hypotheses"][1]
        candidate.update(
            origin="mechanism_template", mechanism_template_id="specific", required_prerequisites=conditions
        )
        candidate["predictions"][0]["discriminates_against"] = []
        body["hypotheses"] = [candidate]
        # Bind the candidate to a different, empty stream in this new investigation.
        body["bindings"]["log_B"]["table"] = t.tables["log_A"]
        await denied(t, ROOT, "unmatched_template", **body)
    body.update(active_preconditions=conditions, key=new_id())
    body["bindings"]["log_B"]["visibility_attested"] = False
    pending, _ = await replay(t, await t.post(ROOT, **body))
    assert pending.hypotheses[0].predictions[0].direction == "unobserved"
    body["bindings"]["log_B"]["visibility_attested"] = True
    checked, _ = await replay(t, await t.post(ROOT, **dict(body, key=new_id())))
    assert checked.hypotheses[0].status == "refuted" and not checked.hypotheses[0].predictions[0].support_refs


def write_accepted_record(edition):
    """Executed by a fresh interpreter in the archived tree, never by the current host."""
    import json
    from pathlib import Path

    import aiosqlite
    from app.db.base import new_id
    from app.db.models_tally import TallyRecord
    from app.tally.host import service
    from app.tally.v2_contracts import ExecutionRequestV2
    from tests.test_tally_v2_e2e_unified import BASE, REGION, TARGET, UnifiedPipeline

    assert Path(service.__file__).resolve().is_relative_to(Path.cwd().resolve())

    class Writer(UnifiedPipeline):
        async def emit(self):
            release = await self.flagship("L2")
            q = ExecutionRequestV2(
                release_id=release.row.id, period=TARGET, reference_period=BASE, groups=[REGION], display={"limit": 1}
            )
            options = {}
            if edition == "tae.graph/3.0.0":
                # The Phase 3 writer retains the Phase 2 path for goal-less requests.
                from app.tally.v2_contracts import AnalysisGoal

                options["goal"] = AnalysisGoal(goal="formula_decompose", comparing=True, groups=[REGION])
            result = await service.execute_v2(self.s, self.actor, q, key=new_id(), **options)
            row = await self.s.get(TallyRecord, result["id"])
            assert row.body["method_manifest"]["edition"] == row.body["analysis"]["edition"] == edition
            Path("original.json").write_bytes(
                json.dumps(row.body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
            )
            await self.s.commit()
            async with self.s.bind.connect() as conn, aiosqlite.connect("application.db") as dest:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.backup(dest)

    Writer("emit").debug()  # Also removes its business database.


def emit_record(directory, commit, edition):
    archive = directory / "writer.tar"
    subprocess.run(
        ["git", "archive", "-o", str(archive), commit, "backend/app", "backend/tests", "packages/harness/src"],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
    )
    with tarfile.open(archive) as files:
        files.extractall(directory, filter="data")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "AGENTLAB_SECRET_KEY") if k in os.environ}
    env.update(
        PYTHONPATH=os.pathsep.join(["backend", "packages/harness/src"]),
        AGENTLAB_DISABLE_DOTENV="1",
        AGENTLAB_DATA_DIR=str(directory / "data"),
    )
    script = inspect.getsource(write_accepted_record) + f"\nwrite_accepted_record({edition!r})"
    subprocess.run([sys.executable, "-B", "-c", script], env=env, cwd=directory, check=True, timeout=120)


@pytest.mark.parametrize(
    "commit,edition",
    [
        ("81dd2e89", "tae.graph/2.0.0"),
        ("3951213c", "tae.graph/2.2.0"),
        ("b3d232fe", "tae.graph/3.0.0"),
    ],
)
async def test_accepted_writers_byte_identical_offline_replay(tmp_path, monkeypatch, commit, edition):
    await asyncio.to_thread(emit_record, tmp_path, commit, edition)
    expected = (tmp_path / "original.json").read_bytes()
    original = json.loads(expected)
    assert original["method_manifest"]["edition"] == original["analysis"]["edition"] == edition
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    # Capture the actual recomputation made by /verify, including display masks and claims.
    name = "_analyze_v3" if edition == "tae.graph/3.0.0" else "_analyze_v2"
    analyze = getattr(service, name)
    computed = []

    def capture(*args, **kwargs):
        replayed = analyze(*args, **kwargs)
        computed.append(replayed)
        return replayed

    monkeypatch.setattr(service, name, capture)
    app_db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/application.db")
    try:
        async with async_sessionmaker(app_db, expire_on_commit=False)() as s:
            with phase3.offline(s):
                actor = await access.resolve_person(s, uid=original["actor_id"])
                async with phase3.api_client(s, actor) as client:
                    check = await post(client, f"records/{original['id']}/verify")
                assert check["verified"] and check["edition"] == edition
                row = await s.get(TallyRecord, original["id"], populate_existing=True)
                assert row.fingerprint == digest(original) and row.body == original
                (actual,) = computed
                assert {"claims", "analysis", "displayed_rows"} <= actual.keys()
                assert (
                    json.dumps(row.body | actual, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
                    == expected
                )
    finally:
        await app_db.dispose()
