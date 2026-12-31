"""Chapter 12. A new parcel ledger through the real learning, analysis and platform hosts.

SQLite always runs. TALLY_P2_POSTGRES_URL and TALLY_P2_MYSQL_URL select additional
dedicated writable databases. Only model HTTP responses are scripted.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import get_args

import httpx
import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import Text, cast, event, literal, select, text, update
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from agentlab_harness.attribution import run_autonomous_attribution
from agentlab_harness.config import HarnessConfig
from agentlab_harness.tool import HarnessToolContext
from app.api import deps, tally
from app.core.config import settings
from app.core.crypto import encrypt
from app.data import engine, introspect
from app.db import base
from app.db.base import Base, new_id, utcnow
from app.db.models import DataSource, Provider, User
from app.db.models_metrics import SemanticMetric
from app.db.models_tally import TallyAction, TallyHead, TallyMaterial, TallyRecord, TallyRegistration, TallyRelease
from app.db.models_tally_v5 import (
    TallyAuditEvent, TallyBlindReceipt, TallyCutoverRoute, TallyExchangeRecord, TallyPlatformJob, TallyTenantPolicy,
)
from app.tally.contracts import Refusal, digest
from app.tally.host import access, agent, learn_reextract, learn_signing, learning, learning_turn, service, trials
from app.tally.host.blind_acceptance import FrozenCoreBlindRunner
from app.tally.host.cutover import enforce_release_cutover, verify_cutover_receipts_offline
from app.tally.host.platform_v5 import verify_platform_receipts_offline
from app.tally.tae.investigation_v4 import InvestigationPlannerV4
from app.tally.tsm import graph
from app.tally.v2_contracts import (
    BlindEnterpriseCaseSpec, BlindStageKind, CutoverSurface, DefinitionGraph, RegistrationCommandV2,
    seal_audit_event, seal_blind_acceptance_receipt, seal_exchange_envelope,
)

ROOT = Path(__file__).resolve().parents[2]
DATABASES = {name: value for name in ("postgres", "mysql")
             if (value := os.getenv(f"TALLY_P2_{name.upper()}_URL"))}
SCOPE = {"tenant_id": "TenantA", "space_id": "workspace"}
LOWER = {**SCOPE, "tenant_id": "tenanta"}
PLATFORM = "v2/platform/"
POLICIES = PLATFORM + "tenants/policies"
QUOTA = PLATFORM + "tenants/quota-check"
CUTOVER = PLATFORM + "cutover"
JOBS = PLATFORM + "jobs"
INVESTIGATIONS = "v2/investigations/v4"
BLIND = "v2/blind-acceptance/"
RECEIPTS = BLIND + "receipts"
MODELS = ("deepseek-v4.1-flash-1214", "qwen/qwen4-35b-a3b")
BASE = {"start": "2026-03-10", "end": "2026-03-11"}
TARGET = {"start": "2026-03-11", "end": "2026-03-12"}
WINDOW = {"subject": "North", "window_start": "2026-03-11T00:00:00Z", "window_end": "2026-03-12T00:00:00Z"}
KNOWN = "2026-03-12T02:00:00Z"
AXES = {"depot_code": "Warehouse", "service_band": "Service class"}
LOGS = {"sorter_feed": "scanner_outage", "handoff_feed": "relabelled"}
CONTROLS = ["missing_obligation", "unmapped_filter_dropped", "cross_tenant_denied", "core_drift_rejected"]


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def client_for(sessions, actor):
    from app.main import tally_refusal

    app = FastAPI()
    app.include_router(tally.router)
    app.add_exception_handler(Refusal, tally_refusal)
    app.dependency_overrides[tally.current_principal] = lambda: actor

    async def request_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[tally.get_session] = request_session
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test/api/tally/")


async def post(client, path, **body):
    response = await client.post(path, json=body)
    assert response.status_code == 200, (path, response.text)
    return response.json()


async def get(client, path, **params):
    response = await client.get(path, params=params)
    assert response.status_code == 200, (path, response.text)
    return response.json()


async def refused(client, path, code, *, status=409, **body):
    response = await client.post(path, json=body)
    assert response.status_code == status, (path, response.text)
    assert response.json()["code"] == code, (path, response.text)
    return response.json()


@contextmanager
def connections(*app_engines):
    """Count actual business opens, including short-lived read-only engines."""
    allowed = {db.sync_engine.pool for db in app_engines}
    opened = []

    def observe(conn):
        if conn.engine.pool not in allowed:
            opened.append(conn.dialect.name)

    event.listen(Engine, "engine_connect", observe)
    try:
        yield opened
    finally:
        event.remove(Engine, "engine_connect", observe)


@contextmanager
def offline(t):
    with connections(*t.ledgers) as opened:
        yield
    assert opened == []


@pytest.fixture(params=["sqlite", *DATABASES])
async def enterprise(request, tmp_path, monkeypatch):
    dialect = request.param
    driver = {"postgres": "postgresql+asyncpg", "mysql": "mysql+aiomysql", "sqlite": "sqlite+aiosqlite"}[dialect]
    url = make_url(DATABASES.get(dialect, f"sqlite+aiosqlite:///{tmp_path}/parcels.db")).set(drivername=driver)
    business = create_async_engine(url)
    host = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/host.db")
    # Keep the older study and evidence tables on their supported application DB.
    # All Phase 5 tables and release heads use the engine under test.
    live = [model.__table__ for model in (
        TallyCutoverRoute, TallyTenantPolicy, TallyPlatformJob, TallyAuditEvent, TallyExchangeRecord,
        TallyBlindReceipt, TallyRelease, TallyHead,
    )]
    schema = None
    ledger = host
    source_ids = []
    names = {}
    try:
        if dialect != "sqlite":
            schema = "parcel_" + new_id()[:12]
            async with business.begin() as conn:
                await conn.execute(CreateSchema(schema))
            ledger = create_async_engine(url, execution_options={"schema_translate_map": {None: schema}},
                                         isolation_level="READ COMMITTED")
            async with ledger.begin() as conn:
                await conn.run_sync(Base.metadata.create_all, tables=live, checkfirst=False)
        local = [table for table in Base.metadata.sorted_tables if table not in live or ledger is host]
        async with host.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=local)
        sessions = async_sessionmaker(ledger, binds={table: host for table in local}, expire_on_commit=False)
        monkeypatch.setattr(base, "SessionLocal", sessions)
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
        async with sessions() as s:
            user = User(username="quality_controller", role="admin", kind="person")
            reader = User(username="shift_lead", role="user", kind="person")
            s.add_all([user, reader])
            await s.commit()
            actor = await access.resolve_person(s, uid=user.id)
            token = deps.set_principal(actor)
            try:
                async with client_for(sessions, actor) as client:
                    yield SimpleNamespace(
                        s=s, actor=actor, user=user, reader=reader, client=client, sessions=sessions,
                        business=business, ledgers=(host, ledger), dialect=dialect, url=url,
                        source_ids=source_ids, names=names, stages=[], calls=[],
                    )
            finally:
                deps.reset_principal(token)
    finally:
        for sid in source_ids:
            await engine.engines.invalidate(sid, broadcast=False)
        try:
            if schema:
                async with business.begin() as conn:
                    await conn.execute(DropSchema(schema, cascade=dialect == "postgres"))
            if names:
                async with business.begin() as conn:
                    for table in names.values():
                        await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        finally:
            if ledger is not host:
                await ledger.dispose()
            await host.dispose()
            await business.dispose()


async def seed_ledger(t):
    """Two days, two warehouses, two service classes and an independent dispatch count."""
    prefix = "p_" + new_id()[:10] + "_"
    t.names.update({k: prefix + k for k in ("parcel_sla", "manifest_close", *LOGS)})
    clock = {"sqlite": "TEXT", "postgres": "TIMESTAMPTZ", "mysql": "TIMESTAMP(6)"}[t.dialect]
    async with t.business.begin() as conn:
        sql = conn.exec_driver_sql
        if t.dialect == "mysql":
            await sql("SET time_zone='+00:00'")
        await sql(f"""CREATE TABLE {t.names['parcel_sla']} (
            tender_day DATE, parcel_no INTEGER, depot_code VARCHAR(12), service_band VARCHAR(12),
            overdue_units INTEGER, reprints INTEGER)""")
        await sql(f"""INSERT INTO {t.names['parcel_sla']} VALUES
            ('2026-03-10',101,'North','Air',1,0), ('2026-03-10',102,'North','Air',0,0),
            ('2026-03-10',103,'North','Land',0,0), ('2026-03-10',104,'North','Land',0,0),
            ('2026-03-10',105,'South','Air',0,0), ('2026-03-10',106,'South','Air',0,0),
            ('2026-03-10',107,'South','Land',1,0), ('2026-03-10',108,'South','Land',0,0),
            ('2026-03-11',109,'North','Air',1,1), ('2026-03-11',110,'North','Air',1,1),
            ('2026-03-11',111,'North','Land',1,0), ('2026-03-11',112,'North','Land',1,0),
            ('2026-03-11',113,'South','Air',1,0), ('2026-03-11',114,'South','Air',0,0),
            ('2026-03-11',115,'South','Land',0,0), ('2026-03-11',116,'South','Land',0,0)""")
        await sql(f"CREATE TABLE {t.names['manifest_close']} (close_day DATE, tendered_count INTEGER)")
        await sql(f"INSERT INTO {t.names['manifest_close']} VALUES ('2026-03-10',8), ('2026-03-11',8)")
        for name in LOGS:
            await sql(f"""CREATE TABLE {t.names[name]} (
                scan_ref VARCHAR(32), facility_ref VARCHAR(12), scan_kind VARCHAR(32),
                opened_utc {clock}, settled_utc {clock}, indexed_utc {clock})""")
        for name, seen in zip(LOGS, ["2026-03-13 00:00:00", "2026-03-12 00:00:00"], strict=True):
            z = "" if t.dialect == "mysql" else "Z"
            await sql(f"""INSERT INTO {t.names[name]} VALUES ('scan-{name}', 'North', '{LOGS[name]}',
                '2026-03-11 01:00:00{z}', '2026-03-11 02:00:00{z}', '{seen}{z}')""")
        for group in (["parcel_sla", "manifest_close"], list(LOGS)):
            tables = [t.names[k] for k in group]
            catalog = await conn.run_sync(introspect.reflect_names, None, tables, set())
            if group == list(LOGS):
                for table in tables:
                    catalog["tables"][table]["watermark_utc"] = KNOWN
            source = DataSource(
                name=prefix + group[0], kind=t.dialect, readonly=True, origin="manual", database=t.url.database,
                host=t.url.host, port=t.url.port, username=t.url.username, password=encrypt(t.url.password),
                schema_cache=catalog,
            )
            t.s.add(source)
            await t.s.commit()
            t.source_ids.append(source.id)


def masked(t, value):
    rendered = json.dumps(value, ensure_ascii=False)
    for private in (*t.names.values(), *t.source_ids, *LOGS, *LOGS.values(), "scan_ref", "parcel_no",
                    '"statement_digest":', "model_call_receipts", "source_origin_id", '"proposed_patch":', "SELECT "):
        assert private not in rendered, private


def stage(t, kind, detail, *ids):
    assert kind == get_args(BlindStageKind)[len(t.stages)]
    assert ids and all(ids)
    masked(t, [detail, *ids])
    t.stages.append(dict(stage=kind, record_ids=list(ids), detail=detail, passed=True, offline_verify_passed=True,
                         masking_clean=True, zero_business_db_opens_on_verify=True))


async def configure(t, model, monkeypatch):
    from app.tally.host import learn_output

    provider = Provider(name="Acceptance", kind="openai_compatible", default_model=model,
                        base_url="http://127.0.0.1:1234/v1" if model == MODELS[1] else "https://model.invalid/v1")
    t.s.add(provider)
    await t.s.commit()
    profile = learn_output.profile(provider)
    provider.extra = {
        learn_output.SETTING: dict(version=profile["version"], target=profile["target"], format="prompt_validated"),
        "reasoning_hint": "enable_thinking" if model == MODELS[0] else "none",
    }
    await t.s.commit()
    await t.s.refresh(provider)
    t.consent = dict(provider=provider.id, approved=True, destination=agent.destination(provider))
    t.model, t.answers = model, []

    async def intercept(transport, request):
        assert request.method == "POST" and str(request.url) == provider.base_url + "/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == model
        mode, answer = t.answers.pop(0)
        message = dict(role="assistant", content=json.dumps(answer, ensure_ascii=False) if mode == "learn" else " ")
        if mode == "learn":
            assert isinstance(transport, httpx2.AsyncHTTPTransport)
            response_type = httpx2.Response
        else:
            assert isinstance(transport, httpx.AsyncHTTPTransport)
            response_type = httpx.Response
            # The model receives authorized status menus, never source coordinates or events.
            for value in (*t.names.values(), *t.source_ids, "scan_ref", "scan-handoff_feed", "scan-sorter_feed"):
                assert value not in request.content.decode()
            assert payload["tool_choice"] == "required" and payload["tools"][0]["function"]["name"] == mode
            context = json.loads(payload["messages"][1]["content"])
            args = answer(context) if callable(answer) else answer
            message["tool_calls"] = [dict(index=0, id="choice", type="function",
                                          function=dict(name=mode, arguments=json.dumps(args, ensure_ascii=False)))]
        response = response_type(200, request=request, json={
            "id": new_id(), "model": model, "created": 1, "object": "chat.completion",
            "choices": [dict(index=0, message=message, finish_reason="stop" if mode == "learn" else "tool_calls")],
            "usage": dict(prompt_tokens=104, completion_tokens=42, total_tokens=146),
        })
        t.calls.append(dict(model=model, http_status=response.status_code, request_digest=digest(payload)))
        return response

    for transport in (httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport):
        monkeypatch.setattr(transport, "handle_async_request", intercept)

    # The scoped authoring compiler grants explore/workflow/investigation by default.
    # Include report and monitor in the definition *before* trial, review and sealing.
    compile_rule = graph.compile_rule

    def approved_uses(*args, **kwargs):
        result = compile_rule(*args, **kwargs)
        result.binding.uses.extend(["report", "monitor"])
        return result

    monkeypatch.setattr(graph, "compile_rule", approved_uses)
    monkeypatch.setattr(trials, "compile_rule", approved_uses)


def proposal(*, native=False, corrected=False):
    text = ("Sum delayed parcels by warehouse and service class, excluding reprinted labels."
            if corrected else "Sum delayed parcels by warehouse and service class for each tender day.")
    fact = dict(table="T1", day="tender_day", keys=["parcel_no"])
    left = dict(op="sum", field="overdue_units")
    if native:
        fact.update(fact_id="consignments")
    if corrected:
        left.update(where=dict(field="reprints", op="eq", values=[0]))
    return dict(name="Late dispatches" if native else "Delayed parcels", unit="parcels",
                fact=fact, axes=AXES, variants=[dict(meaning="Past promise", quote=text, left=left)])


def assert_http(receipts, model, n):
    assert len(receipts) == n
    for item in receipts:
        assert item["model"] == model and type(item["http_status"]) is int and item["http_status"] == 200


async def learn(t, *, native=False, correction=None):
    raw = proposal(native=native, corrected=bool(correction))
    text = raw["variants"][0]["quote"]
    sources = [dict(source_id=t.source_ids[0], table=t.names[k]) for k in ("parcel_sla", "manifest_close")]
    if native:
        return await post(t.client, "learning/manual", zone="UTC", materials=text, sources=sources, proposal=raw)
    if correction:
        # The signed study retains the impact statement as its verbatim source.
        raw["variants"][0]["quote"] = correction["materials"]
    t.answers.extend([("learn", raw)] * 2)
    if correction:
        study = await post(t.client, f"learning/{correction['id']}/answer", response=text, answer_kind="correction",
                           revision=correction["revision"], request_id=new_id(), consent=t.consent)
    else:
        study = await post(t.client, "learning", materials=text, zone="UTC", sources=sources,
                           consent=t.consent, request_id=new_id())
    assert not t.answers
    with offline(t):
        row = await learning.study(t.s, t.actor, study["id"])
        await learn_signing.authenticate(t.s, row)
        projection = learn_signing.projection(row)
        actions = await learning_turn.actions(t.s, t.actor)
        usage = next(a["usage"] for a in actions if a["action"] == projection["action_id"])
        assert learn_reextract.verify(projection, usage)
        assert_http(t.calls[-2:], t.model, 2)
        assert len(usage["models"]) == 2
        assert all(type(m["http_status"]) is int and m["http_status"] == 200 for m in usage["models"])
        assert row.state["independent_extraction"]["status"] == "compared"
    return study


async def publish(t, study, *, previous=None):
    path = f"learning/{study['id']}"
    packet = await post(t.client, path + "/review-packet", revision=study["revision"], variant_index=0,
                        period=TARGET, batch=dict(table="T2", day="close_day", count="tendered_count"))
    assert packet["achieved_assurance"] == "L2"
    command = RegistrationCommandV2(
        study_id=study["id"], packet_id=packet["packet_id"], expected_head_revision=packet["head_revision"],
        option_digest=packet["option_digest"], variant_index=0, period=packet["period"], assurance_level="L2",
        confirm_semantics=True, confirm_authority=True, roster_binding=packet["recommended_roster"],
        fact_controls=packet.get("fact_controls", {}),
        exception_dispositions=[dict(item_id=x["item_id"], action="apply") for x in packet["exceptions"]],
    )
    registered = await post(t.client, path + "/register-v2", **command.wire())
    assert not registered["progress"]["can_submit"]
    trial = await post(t.client, path + "/trial", revision=registered["revision"], request_id=new_id())
    assert trial["progress"]["can_submit"], trial["progress"]["verification"]
    with offline(t):
        registration = await t.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == study["id"]))
        assert registration.status == "active" and registration.sealed_trial_id == trial["resources"]["action"]
        await learn_signing.authenticate(t.s, await learning.study(t.s, t.actor, study["id"]))
    options = {}
    if previous:
        options["continuity"] = {name: name for name in previous.d.program.domains} | {"reprints": None}
    draft = await post(t.client, path + "/draft", revision=trial["revision"], request_id=new_id(),
                       basis="Dispatch count reconciled", index=0, independent=False,
                       readers=[t.user.username, t.reader.username], **options)
    for step in ("model", "binding"):
        await post(t.client, f"drafts/{draft['id']}/review", step=step, fingerprint=draft["fingerprint"],
                   reason="Checked day and shipment grain")
    published = await post(t.client, f"drafts/{draft['id']}/publish")
    with offline(t):
        rel = await access.authorize(t.s, t.actor, published["release_id"], purpose="explore")
        evidence = rel.row.manifest["definition"]["provenance"]["evidence"]["registration"]
        assert evidence["sealed_trial_id"] == registration.sealed_trial_id
        assert rel.row.fingerprint == digest(rel.row.manifest)
        reader = await access.resolve_person(t.s, uid=t.reader.id)
        async with client_for(t.sessions, reader) as client:
            view = await get(client, f"releases/{published['release_id']}")
            assert "manifest_data" not in view
            masked(t, view)
    return rel


async def query_and_discover(t):
    native = await publish(t, await learn(t, native=True))
    assert isinstance(native.d, DefinitionGraph)
    query = dict(release_id=native.row.id, period=TARGET, reference_period=BASE, query_budget=32)
    reader = await access.resolve_person(t.s, uid=t.reader.id)
    async with client_for(t.sessions, reader) as client:
        comparison = await post(client, "v2/execute", request=query, key=new_id())
        assert comparison["analysis"]["comparison"]["value"] == "3"
        goal = dict(goal="multi_dim_discover", comparing=True)
        plan = await post(client, "v2/plan-analysis", request=query, goal=goal)
        assert set(plan["groups"]) == {access.logical_id(name) for name in AXES}
        survey = await post(client, "v2/discover", request=query, goal=goal, plan_id=plan["plan_id"],
                            search=dict(max_candidates=12), cancellation_budget=1, key=new_id())
        assert survey["axis_discovery"] == plan["axis_discovery"]
        assert survey["search"]["search_scope"] == "global"
        pairs = {frozenset(c["predicate"].values()): c["global_net"] for c in survey["search"]["candidates"]
                 if len(c["predicate"]) == 2}
        assert pairs[frozenset(("North", "Land"))] == "2"
        assert pairs[frozenset(("South", "Land"))] == "-1"
        with offline(t):
            for result, kind in ((comparison, "query_compare"), (survey, "multidim_discover")):
                check = await post(client, f"v2/records/{result['id']}/verify")
                assert check["verified"]
                masked(t, [check, result])
                stage(t, kind, "Verified against both dispatch windows", result["id"])
    return native


@pytest.mark.parametrize("model", MODELS, ids=["deepseek", "qwen"])
async def test_blind_enterprise(enterprise, model, monkeypatch, tmp_path):
    t = enterprise
    snapshot = dict(git_commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                    core_roots=["backend/app/tally"])
    before = await post(t.client, BLIND + "snapshot", **snapshot)
    spec = BlindEnterpriseCaseSpec(
        **SCOPE, case_id="parcel_" + new_id(), unseen_domain_tag="parcel_fulfillment_sla_ledger",
        frozen_core_digest=before["core_digest"], database_dialects=[t.business.dialect.name],
        required_stages=list(get_args(BlindStageKind)), expected_refusal_controls=CONTROLS,
    )
    await seed_ledger(t)
    await configure(t, model, monkeypatch)
    release = await publish(t, await learn(t))
    trial_id = release.row.manifest["definition"]["provenance"]["evidence"]["registration"]["sealed_trial_id"]
    stage(t, "learn", f"Signed trial after independent extraction by {model}", trial_id, release.row.id)
    native = await query_and_discover(t)
    revised = await investigate_and_amend(t, release)
    await tenant_controls(t)
    await surface_cutover(t, revised, release)
    await exchange(t, native)
    after = await post(t.client, BLIND + "snapshot", **snapshot)
    await blind_receipt(t, spec, before, after, tmp_path)


async def execute_point(t, rel):
    query = dict(release_id=rel.row.id, period=TARGET, operations=["C01", "C02"],
                 groups=[next(iter(rel.d.program.roles))])
    plan = await post(t.client, "plan", **query)
    result = await post(t.client, "execute", request=query, key=new_id(), plan_id=plan["plan_id"])
    return await t.s.get(TallyRecord, result["id"], populate_existing=True)


def hypotheses(defect):
    items = []
    for key, other, label, explanation in (
        ("A", "B", "Sorting interruption", "A mechanical interruption was recorded during sorting."),
        ("B", "A", "Replacement labels", "New labels were issued during the dispatch window."),
    ):
        origin = "data_quality" if key == "A" else ("definition_defect" if defect else "llm_proposed")
        prediction = dict(prediction_id="scan_" + key, target_role="dispatch", log_binding_id="channel_" + key,
                          expected_outcome="present", discriminates_against=["hyp_" + other])
        items.append(dict(hypothesis_id="hyp_" + key, label=label, proposition=explanation,
                          origin=origin, predictions=[prediction]))
    return dict(hypotheses=items)


def redirect(context):
    assert context["observations"] == [dict(hypothesis_id="hyp_A", status="refuted", direction="refuted")]
    assert context["menu"][0]["prediction_id"] == "scan_B"
    return dict(prediction_id="scan_B")


def cite(context):
    example, = context["counterexamples"]
    return dict(counterexample_ref_id=example["ref_id"], proposed_patch=dict(
        defect_kind=context["defect_kind"], replacement_rule="Exclude labels issued again from the late count."))


def full_envelope(row, material):
    wire = deepcopy(row.body["investigation"])
    for probe in wire["probes"]:
        probe["events"] = material.content["events"][probe["probe_id"]]
    verified = InvestigationPlannerV4.verify_envelope_offline(wire)
    assert canonical(verified.wire()) == canonical(wire)
    return verified


async def read_as_author(t, path):
    """Records are personal. Reopen under the author's actual reduced role."""
    prior = t.user.role
    t.user.role = "user"
    await t.s.commit()
    try:
        reader = await access.resolve_person(t.s, uid=t.user.id)
        assert not reader.at_least("builder")
        with offline(t):
            async with client_for(t.sessions, reader) as client:
                view = await get(client, path)
                assert (await post(client, path + "/verify"))["verified"]
                masked(t, view)
                return view
    finally:
        t.user.role = prior
        await t.s.commit()


async def investigate(t, anchor, *, preserved=None, missing=False):
    defect = preserved is not None
    t.answers.extend([("propose_hypotheses", hypotheses(defect)), ("choose_next_step", {"prediction_id": "scan_A"})])
    if not missing:
        t.answers.append(("choose_next_step", redirect))
    scope = {}
    if defect:
        t.answers.append(("choose_next_step", cite))
        claim = next(c for c in anchor.body["analysis"]["claims"] if c["kind"] == "C02")
        scope = dict(affected_record_ids=[anchor.id], affected_claim_ids=[claim["id"]],
                     preserved_record_ids=[preserved.id], proposed_patch=dict(name="Distinct delayed parcels"))
    bindings = {}
    for key, (table, hit) in zip(("channel_A", "channel_B"), LOGS.items(), strict=True):
        bindings[key] = dict(
            binding_id=key, source_id=t.source_ids[1], table=t.names[table], source_origin_id="operations_journal",
            event_id_column="scan_ref", subject_column="facility_ref", status_column="scan_kind",
            event_start_column="opened_utc", event_end_column="settled_utc", known_at_column="indexed_utc",
            obligation_attested=not (missing and key == "channel_A"), visibility_attested=True,
            detection_capability_attested=True, support_statuses=[hit], late_minutes=60,
        )
    body = dict(release_id=anchor.release_id, key=new_id(), anchor_record_id=anchor.id, **WINDOW,
                known_at=KNOWN, bindings=bindings, anomaly=dict(metric_name="Delayed parcels", delta=3, **WINDOW),
                consent=t.consent, budget=dict(max_model_calls=len(t.answers), max_rounds=2), **scope)
    start = len(t.calls)
    with connections(*t.ledgers) as opened:
        result = await post(t.client, INVESTIGATIONS, **body)
    assert opened and set(opened) == {t.business.dialect.name}
    assert not t.answers
    masked(t, result)
    uid = result["id"]
    with offline(t):
        check = await post(t.client, f"{INVESTIGATIONS}/{uid}/verify")
        assert check["verified"] and check["scope"] == "offline"
        row = await t.s.get(TallyRecord, uid)
        material = await t.s.get(TallyMaterial, uid)
        plan = full_envelope(row, material)
        assert plan.envelope_digest == check["envelope_digest"]
        calls = material.content["model_call_receipts"]
        assert_http(calls, t.model, len(t.calls) - start)
        assert [r["request_digest"] for r in calls] == [r["request_digest"] for r in t.calls[start:]]
    first = plan.probes[0]
    assert first.binding_id == "channel_A" and not first.events
    proof = first.coverage_proof
    assert proof.scanned_rows == 0 and proof.closed_watermark_proven and not proof.truncated
    if missing:
        assert not proof.obligation_proven and proof.gaps and not proof.absent_refutation_allowed
        assert not plan.redirects and plan.hypotheses[0].predictions[0].direction == "unobserved"
        assert len(plan.probes) == 1 and plan.stopping_reason != "confirmed"
        return plan
    assert proof.obligation_proven and proof.visibility_proven and proof.detection_capability_proven
    assert proof.absent_refutation_allowed and plan.consumed.queries_used == plan.consumed.rounds_used == 2
    change, = plan.redirects
    assert (change.at_round, change.from_hypothesis_id, change.to_hypothesis_id) == (1, "hyp_A", "hyp_B")
    assert change.trigger_evidence_direction == "refuted" and change.trigger_coverage_proof_id == proof.proof_id
    second = plan.probes[1]
    assert second.binding_id == "channel_B" and second.events[0].event_id == "scan-handoff_feed"
    assert [h.status for h in plan.hypotheses] == ["refuted", "supported"]
    assert plan.stopping_reason == ("definition_amendment_required" if defect else "confirmed")
    if defect:
        pause, = plan.claim_pauses
        assert pause.affected_claim_ids == scope["affected_claim_ids"] and pause.status == "paused"
        assert pause.preserved_record_ids == [preserved.id]
        amendment, = plan.amendment_proposals
        assert amendment.pause_id == pause.pause_id and amendment.counterexample_refs[0].record_id == second.probe_id
        assert amendment.proposed_patch["replacement_rule"].startswith("Exclude labels")
    else:
        view = await read_as_author(t, f"{INVESTIGATIONS}/{uid}")
        assert view == result
        for private in ("channel_A", "channel_B", second.events[0].stream_digest, proof.statement_digest):
            assert private not in json.dumps(view)
    return plan


async def investigate_and_amend(t, release):
    point = await execute_point(t, release)
    preserved = await execute_point(t, release)
    original = canonical(point.body)
    insufficient = await investigate(t, point, missing=True)
    confirmed = await investigate(t, point)
    stage(t, "investigate_redirect", "Missing obligation blocked a refutation. Closed coverage redirected the inquiry.",
          insufficient.investigation_id, confirmed.investigation_id)
    defect = await investigate(t, point, preserved=preserved)
    state = await get(t.client, f"records/{point.id}")
    assert state["validity"]["invalidated"] == ["C02"] and state["validity"]["remaining"] == ["C01"]
    await refused(t.client, "reports", "claim_paused", points=[point.id], key=new_id())
    assert (await post(t.client, "reports", points=[preserved.id], key=new_id()))["id"]
    proposal_id = defect.amendment_proposals[0].proposal_id
    path = f"v2/amendments/{proposal_id}"
    preview = await post(t.client, path + "/preview-diff")
    assert not preview["has_conflicts"] and preview["invalidated_record_ids"] == [point.id]
    assert preview["preserved_record_ids"] == [preserved.id]
    saved = await post(t.client, path + "/submit", approved=True, diff_digest=preview["diff_digest"])
    assert saved["status"] == "submitted_to_study"
    study = await get(t.client, f"learning/{saved['linked_study_id']}")
    assert study["amendment"]["preview"] == preview
    revised = await publish(t, await learn(t, correction=study), previous=release)
    assert revised.row.family == release.row.family and revised.row.version == release.row.version + 1
    path = f"records/{point.id}/restate"
    preview = await post(t.client, path, release_id=revised.row.id)
    assert preview["origin"]["original"] == point.id
    result = await post(t.client, path, release_id=revised.row.id, plan_id=preview["plan"]["plan_id"], key=new_id())
    with offline(t):
        assert (await post(t.client, f"records/{result['id']}/verify"))["verified"]
        await t.s.refresh(point)
        assert canonical(point.body) == original
        new = await t.s.get(TallyRecord, result["id"])
        for record, expected in ((point, "5"), (new, "3")):
            claim = next(c for c in record.body["analysis"]["claims"] if c["kind"] == "C01")
            assert claim["payload"]["value"] == expected
        assert (await read_as_author(t, f"records/{new.id}"))["id"] == new.id
    stage(t, "amend_restate", "Only the selected grouping claim was paused. Restated count fell from five to three.",
          defect.investigation_id, proposal_id, point.id, preserved.id, result["id"])
    return revised


async def tenant_controls(t):
    client = t.client
    policies, jobs = [], []
    with offline(t):
        for scope, capacity in ((SCOPE, 1), (LOWER, 2)):
            policy = await post(client, POLICIES, **scope, allowed_actor_ids=[t.actor.user_id],
                                allowed_source_ids=t.source_ids, max_concurrent_jobs=capacity,
                                max_rows_per_query=16, max_daily_queries=2, max_model_calls_per_day=3)
            assert not policy["allow_cross_tenant_read"] and not policy["allow_cross_tenant_template_share"]
            assert (await get(client, POLICIES, **scope))["policies"] == [policy]
            policies.append(policy)
            request = dict(**scope, source_ids=t.source_ids, requested_rows=16, requested_model_calls=2)
            assert (await post(client, QUOTA, **request))["allowed"]
            over = await post(client, QUOTA, **scope, requested_rows=17)
            assert not over["allowed"] and over["violated_limits"] == ["max_rows_per_query"]
            booking = dict(**request, kind="analysis", idempotency_key="tender-close", request_digest=digest(TARGET))
            job = await post(client, JOBS + "/reserve", **booking)
            assert job["state"] == "queued" and not job["deduplicated"]
            retry = await post(client, JOBS + "/reserve", **booking)
            assert retry["job_id"] == job["job_id"] and retry["deduplicated"]
            await refused(client, JOBS + "/reserve", "idempotency_conflict",
                          **(booking | dict(request_digest=digest(BASE))))
            held = await post(client, QUOTA, **scope)
            usage = held["usage"]
            assert (usage["active_jobs"], usage["daily_queries_used"], usage["daily_model_calls_used"]) == (1, 1, 2)
            assert held["allowed"] == (capacity == 2)
            cancel = f"{JOBS}/{job['job_id']}/cancel"
            cancelled = await post(client, cancel, **scope, reason="Dispatch review complete")
            assert cancelled["state"] == "cancelled" and cancelled["cancelled_at"]
            assert cancelled["cancel_reason"] == "Dispatch review complete"
            assert await post(client, cancel, **scope, reason="Repeated request") == cancelled
            assert (await post(client, QUOTA, **scope))["usage"]["active_jobs"] == 0
            jobs.append(cancelled)
        assert len({job["job_id"] for job in jobs}) == 2
        await refused(client, QUOTA, "cross_tenant_denied", status=403, **SCOPE, caller_tenant_id=LOWER["tenant_id"])
        events = []
        for scope in (SCOPE, LOWER):
            batch = (await get(client, PLATFORM + "audit", **scope))["events"]
            assert batch and all(e["tenant_id"] == scope["tenant_id"] for e in batch)
            assert sum(e["outcome"] == "cancelled" for e in batch) == 1
            assert any(e["refusal_code"] == "cross_tenant_denied" for e in batch) == (scope == SCOPE)
            masked(t, batch)
            events.extend(batch)
        assert verify_platform_receipts_offline(policies=policies, jobs=jobs, events=events) == dict(
            policies=2, jobs=2, events=len(events))


def harness_context():
    return HarnessToolContext(session_id=new_id(), turn_id=new_id(), run_id=new_id(),
                              mode="governed", config=HarnessConfig())


async def legacy_query(t, key):
    ctx = harness_context()
    with connections(*t.ledgers) as opened:
        result = await run_autonomous_attribution(ctx, metric_key=key, filters={"warehouse": "North"})
    assert opened and "Q1" in ctx.evidence_catalog
    gate = result["stages"]["l0_gate"]
    assert gate["query_ref"] == "Q1" and (gate["base_value"], gate["target_value"]) == (1, 4)
    return canonical(gate["scope_filters"])


async def blocked_queries(t, key, code):
    with offline(t):
        for filters in (None, {"warehouse": "North"}, {"unknown": "x"}):
            ctx = harness_context()
            with pytest.raises(Refusal) as failure:
                await run_autonomous_attribution(ctx, metric_key=key, filters=filters)
            error = failure.value
            expected = "unmapped_filter_dropped" if filters == {"unknown": "x"} and code != "cutover_corrupt" else code
            assert (error.status, error.code, error.details["fallback_blocked"]) == (409, expected, True)
            assert not ctx.evidence_catalog and not ctx.sql_reports


async def activate(t, rel, *, paused=False):
    head = await t.s.get(TallyHead, rel.row.family, populate_existing=True)
    await post(t.client, f"releases/{rel.row.id}/activate", generation=head.generation,
               reason="Review dispatch rules", paused=paused)


async def sealed_records(t):
    rows = await t.s.execute(select(TallyRecord.id, TallyRecord.body, TallyRecord.fingerprint).order_by(TallyRecord.id))
    return {uid: (canonical(body), fingerprint) for uid, body, fingerprint in rows}


@pytest.mark.parametrize("enterprise", ["sqlite"], indirect=True)
@pytest.mark.parametrize("column", [
    "truncated_json", "body", "id", "event_id", "actor_id", "surface", "category", "action", "outcome",
    "event_digest", "recorded_at", "created_at",
])
async def test_sqlite_audit_corruption_is_scoped(enterprise, column):
    t = enterprise
    damaged = [LOWER]
    if column not in ("id", "event_id"):  # Unique indexes cannot share a corrupt byte string.
        damaged.append(dict(SCOPE, space_id="other"))
    with offline(t):
        for scope in (SCOPE, *damaged):
            await post(t.client, POLICIES, **scope, allowed_actor_ids=[t.actor.user_id])
        clean = await get(t.client, PLATFORM + "audit", **SCOPE)
        assert len(clean["events"]) == 1
        raw = '{"broken":"测试'.encode("utf-8")[:-1]
        if column == "truncated_json":
            column, raw = "body", b'{"broken'
        await t.s.execute(text(
            f"UPDATE tally_audit_events SET {column} = CAST(:raw AS TEXT) "
            "WHERE tenant_id = :tenant_id AND space_id = :space_id"
        ), [dict(scope, raw=raw) for scope in damaged])
        await t.s.commit()
        assert await get(t.client, PLATFORM + "audit", **SCOPE) == clean
        for scope in damaged:
            response = await t.client.get(PLATFORM + "audit", params=scope)
            assert response.status_code == 409 and response.json()["code"] == "audit_corrupt"


async def test_cutover_audit_does_not_round_up(enterprise):
    """MySQL DATETIME(0) rounds a fractional index up while platform verification truncates."""
    t = enterprise
    request = dict(**SCOPE, purpose="gateway", object_id="dispatches", surface="gateway_mcp_a2a")
    with offline(t):
        # Bound the real audit write between the signed decision and the HTTP return.
        # Retry if a slow request straddles a second boundary. No clock interception.
        for _ in range(5):
            now = utcnow().microsecond
            if not 500_000 <= now < 750_000:
                await asyncio.sleep(((510_000 - now) % 1_000_000) / 1_000_000)
            decision = await post(t.client, CUTOVER + "/resolve", **request)
            returned = utcnow()
            stamp = datetime.fromisoformat(decision["decided_at"])
            second = stamp.replace(microsecond=0)
            if stamp.microsecond >= 500_000 and returned.replace(microsecond=0) == second:
                break
        else:
            pytest.fail("Could not bound an audit write inside the second half of a second")
        batch = (await get(t.client, PLATFORM + "audit", **SCOPE))["events"]
        audit, = [e for e in batch if e["metadata"].get("decision_digest") == decision["decision_digest"]]
        indexed = await t.s.scalar(
            select(TallyAuditEvent.recorded_at).where(TallyAuditEvent.event_id == audit["event_id"])
        )
        assert indexed == datetime.fromisoformat(audit["recorded_at"]) == second
        assert verify_platform_receipts_offline(events=[audit])["events"] == 1


async def register_legacy_metric(t, key):
    t.s.add(SemanticMetric(key=key, name="Delays", source_id=t.source_ids[0], table_name=t.names["parcel_sla"],
                           date_column="tender_day", sql_expression="SUM(overdue_units)",
                           dimensions=[dict(key="warehouse", label="Warehouse", column="depot_code")]))
    await t.s.commit()


@pytest.fixture
async def signed_release(enterprise, monkeypatch):
    await seed_ledger(enterprise)
    await configure(enterprise, MODELS[0], monkeypatch)
    return await publish(enterprise, await learn(enterprise))


async def register_route(t, release, purpose, surface, *, scope=SCOPE):
    entry = await post(t.client, CUTOVER, **scope, object_id=release.object_id, purpose=purpose,
                       writer_authority="tsm2", release_id=release.id, enabled_surfaces=[surface])
    return await t.s.scalar(select(TallyCutoverRoute).where(TallyCutoverRoute.entry_id == entry["entry_id"]))


async def alter_index(t, row, column):
    """Change exactly one coordinate, preserving the seal, body and timestamp."""
    model = type(row)

    def columns():
        return {c.key: getattr(row, c.key) for c in model.__table__.columns}

    await t.s.refresh(row)
    before = columns()
    value = "monitor" if column == "purpose" else "other"
    assert before[column] != value
    stmt = update(model).where(model.id == row.id).values({column: value})
    if model is TallyCutoverRoute:
        stmt = stmt.values(updated_at=model.updated_at)
    await t.s.execute(stmt)
    await t.s.commit()
    await t.s.refresh(row)
    assert columns() == before | {column: value}


@pytest.mark.parametrize("column", ["tenant_id", "space_id", "object_id", "purpose"])
async def test_registry_drift_blocks_resolution_and_duplicate_writer(enterprise, signed_release, column):
    t, release = enterprise, signed_release.row
    route = await register_route(t, release, "gateway", "gateway_mcp_a2a")
    await alter_index(t, route, column)
    scope = dict(**SCOPE, object_id=release.object_id, purpose="gateway")
    resolve = dict(scope, surface="gateway_mcp_a2a")
    create = dict(scope, revision=1, release_id=release.id, writer_authority="tsm2",
                  enabled_surfaces=["gateway_mcp_a2a"])
    with offline(t):
        audit = set(await t.s.scalars(select(TallyAuditEvent.event_id)))
        responses = [
            await t.client.post(CUTOVER + "/resolve", json=resolve),
            await t.client.post(CUTOVER + "/resolve", json=resolve | LOWER),
            await t.client.get(CUTOVER, params=SCOPE),
            await t.client.post(CUTOVER + "/rollback", json=dict(scope, expected_revision=1)),
            await t.client.post(CUTOVER, json=create),
        ]
        assert [(r.status_code, r.json().get("code"), r.json().get("fallback_blocked")) for r in responses] == [
            (409, "cutover_corrupt", True)
        ] * len(responses)
        assert set(await t.s.scalars(select(TallyAuditEvent.event_id))) == audit
        assert list(await t.s.scalars(select(TallyCutoverRoute.entry_id))) == [route.entry_id]


@pytest.fixture
async def disjoint_route(enterprise, signed_release):
    t = enterprise
    other = await publish(t, await learn(t, native=True))
    assert other.row.object_id != signed_release.row.object_id
    route = await register_route(t, other.row, "attribution", "harness_diagnostics", scope=LOWER)
    return other, route


@pytest.mark.parametrize("column", ["body", "object_id"])
async def test_unreadable_route_body_is_isolated(enterprise, signed_release, disjoint_route, column):
    t = enterprise
    other, broken = disjoint_route
    # SQLite accepts truncated JSON text. The other engines require a valid JSON value,
    # so store the same text as a scalar instead of a registry object.
    truncated = '{"broken'
    condition = TallyCutoverRoute.entry_id == broken.entry_id
    value = literal(truncated) if t.dialect == "sqlite" else truncated
    await t.s.execute(update(TallyCutoverRoute).where(condition).values(
        {column: value, "updated_at": TallyCutoverRoute.updated_at},
    ).execution_options(synchronize_session=False))
    await t.s.commit()
    raw = await t.s.scalar(select(cast(getattr(TallyCutoverRoute, column), Text)).where(condition))
    assert (json.loads(raw) if column == "body" and t.dialect != "sqlite" else raw) == truncated
    await check_unreadable_route_isolation(t, signed_release, other)


@pytest.mark.parametrize("enterprise", ["sqlite"], indirect=True)
@pytest.mark.parametrize("column", [
    "body", "id", "entry_id", "object_id", "space_id", "tenant_id", "release_id", "actor_id", "entry_digest", "purpose",
    "revision",
])
async def test_sqlite_truncated_utf8_route_is_isolated(enterprise, signed_release, disjoint_route, column):
    t = enterprise
    other, broken = disjoint_route
    key = "id" if column == "entry_id" else "entry_id"
    params = {"uid": getattr(broken, key)}
    # Keep SQLite's storage class TEXT, with the last character missing its final byte.
    await t.s.execute(text(
        f"UPDATE tally_cutover_routes SET {column} = CAST(X'7B2262726F6B656E223A22E6B58BE8AF' AS TEXT) "
        f"WHERE {key} = :uid"
    ), params)
    await t.s.commit()
    query = text(f"SELECT typeof({column}), CAST({column} AS BLOB) FROM tally_cutover_routes WHERE {key} = :uid")
    stored = (await t.s.execute(query, params)).one()
    assert stored == ("text", '{"broken":"测试'.encode("utf-8")[:-1])
    await check_unreadable_route_isolation(t, signed_release, other)


async def check_unreadable_route_isolation(t, rel, other):
    # Exercise unrelated application paths, including a real Q1 on the legacy metric.
    point = await execute_point(t, rel)
    issue = dict(points=[point.id], key=new_id())
    report = await post(t.client, "reports", **issue)
    assert await post(t.client, "reports", **issue) == report
    for delivery in (dict(channel="export"), dict(channel="inbox", username=t.reader.username)):
        sent = await post(t.client, f"reports/{report['id']}/deliver", **delivery)
        assert sent["delivery"]["record_id"] == report["id"]
    await register_legacy_metric(t, rel.row.object_id)
    await legacy_query(t, rel.row.object_id)
    await register_legacy_metric(t, other.row.object_id)
    await blocked_queries(t, other.row.object_id, "cutover_corrupt")

    with offline(t):
        request = dict(**SCOPE, object_id=rel.row.object_id, purpose="gateway", surface="gateway_mcp_a2a")
        initial = await post(t.client, CUTOVER + "/resolve", **request)
        assert initial["allowed"] and initial["resolved_authority"] == "legacy"
        clean = await register_route(t, rel.row, "gateway", "gateway_mcp_a2a")
        active = await post(t.client, CUTOVER + "/resolve", **request)
        assert active["allowed"] and active["release_id"] == rel.row.id
        assert (await get(t.client, CUTOVER, tenant_id=SCOPE["tenant_id"]))["routes"] == [clean.body]

        scope = dict(**LOWER, object_id=other.row.object_id, purpose="attribution")
        denial = await refused(t.client, CUTOVER + "/resolve", "cutover_corrupt", **scope,
                               surface="harness_diagnostics")
        assert denial["fallback_blocked"] is True
        await refused(t.client, CUTOVER, "cutover_corrupt", **scope, release_id=other.row.id,
                      enabled_surfaces=["harness_diagnostics"], writer_authority="tsm2")
        await refused(t.client, "plan", "cutover_corrupt", release_id=other.row.id, period=TARGET, operations=["C01"])
        for params in (LOWER, {}):
            response = await t.client.get(CUTOVER, params=params)
            assert response.status_code == 409 and response.json()["code"] == "cutover_corrupt"


@pytest.mark.parametrize("column", ["object_id", "purpose"])
async def test_attribution_scope_corruption_blocks_q1(enterprise, signed_release, column):
    t, key = enterprise, signed_release.row.object_id
    await register_legacy_metric(t, key)
    await legacy_query(t, key)
    route = await register_route(t, signed_release.row, "attribution", "harness_diagnostics")
    await alter_index(t, route, column)
    await blocked_queries(t, key, "cutover_corrupt")


@pytest.mark.parametrize("purpose", ["gateway", "report"])
@pytest.mark.parametrize("table,column", [
    ("route", "object_id"), ("route", "space_id"), ("route", "purpose"),
    ("release", "object_id"), ("release", "space_id"),
])
async def test_release_scope_corruption_blocks_excluded_surface(enterprise, signed_release, purpose, table, column):
    t, rel = enterprise, signed_release
    point = await execute_point(t, rel)
    query = dict(release_id=rel.row.id, period=TARGET, operations=["C01"])
    issue = dict(points=[point.id], key=new_id())
    report = await post(t.client, "reports", **issue)
    deliver = f"reports/{report['id']}/deliver"
    channels = [dict(channel="export"), dict(channel="inbox", username=t.reader.username)]

    # The intact entry excludes its own surface but cannot govern another purpose.
    enabled = "weekly_report" if purpose == "gateway" else "gateway_mcp_a2a"
    route = await register_route(t, rel.row, purpose, enabled)
    if purpose == "gateway":
        assert (await post(t.client, "reports", points=[point.id], key=new_id()))["id"]
        assert await post(t.client, "reports", **issue) == report
        for delivery in channels:
            assert (await post(t.client, deliver, **delivery))["delivery"]["record_id"] == report["id"]
    else:
        assert (await post(t.client, "plan", **query))["plan_id"]

    async def check_denied(code):
        if purpose == "gateway":
            calls = [("plan", query)]
        else:
            calls = [("reports", dict(issue, key=new_id())), ("reports", issue)]
            calls.extend((deliver, body) for body in channels)
        with offline(t):
            actions = set(await t.s.scalars(select(TallyAction.id)))
            for path, body in calls:
                denial = await refused(t.client, path, code, **body)
                assert denial["fallback_blocked"] is True
            assert set(await t.s.scalars(select(TallyAction.id))) == actions

    await check_denied("cutover_active")
    await alter_index(t, route if table == "route" else rel.row, column)
    await check_denied("cutover_corrupt")
    if table == "release":
        # Resolve the enabled surface to exercise the router's own release validation.
        denial = await refused(t.client, CUTOVER + "/resolve", "cutover_corrupt", **SCOPE,
                               object_id=route.object_id, purpose=purpose, surface=enabled)
        assert denial["fallback_blocked"] is True


async def test_disjoint_corrupt_routes_leave_unregistered_surfaces_usable(enterprise, signed_release):
    t, rel = enterprise, signed_release
    other = await publish(t, await learn(t, native=True))
    assert other.row.id != rel.row.id and other.row.object_id != rel.row.object_id
    for purpose, surface in (("gateway", "gateway_mcp_a2a"), ("report", "weekly_report"),
                             ("attribution", "harness_diagnostics")):
        await alter_index(t, await register_route(t, other.row, purpose, surface), "space_id")
    await refused(t.client, "plan", "cutover_corrupt", release_id=other.row.id, period=TARGET, operations=["C01"])
    point = await execute_point(t, rel)
    report = await post(t.client, "reports", points=[point.id], key=new_id())
    assert (await post(t.client, f"reports/{report['id']}/deliver", channel="export"))["delivery"]
    await register_legacy_metric(t, rel.row.object_id)
    await legacy_query(t, rel.row.object_id)
    with offline(t), pytest.raises(ValueError, match="unmapped_filter_dropped.*unknown"):
        await run_autonomous_attribution(harness_context(), metric_key=rel.row.object_id, filters={"unknown": "x"})


async def test_release_routes_require_an_unambiguous_tenant(enterprise, signed_release):
    t, release = enterprise, signed_release.row
    first = await register_route(t, release, "gateway", "weekly_report")
    await register_route(t, release, "gateway", "gateway_mcp_a2a", scope=LOWER)
    query = dict(release_id=release.id, period=TARGET, operations=["C01"])
    await refused(t.client, "plan", "tenant_mismatch", status=403, **query)
    t.s.info["tenant_id"] = LOWER["tenant_id"]
    request = dict(release_id=release.id, surface="gateway_mcp_a2a", purpose="gateway")
    decision = await enforce_release_cutover(t.s, t.actor, **request)
    assert decision.allowed and decision.tenant_id == LOWER["tenant_id"]
    # Every linked candidate must verify, even when the bound tenant has an intact route.
    await alter_index(t, first, "purpose")
    with pytest.raises(Refusal) as failure:
        await enforce_release_cutover(t.s, t.actor, **request)
    assert (failure.value.status, failure.value.code) == (409, "cutover_corrupt")


async def test_rollback_without_release_link_still_checks_sealed_scope(enterprise, signed_release):
    t, release = enterprise, signed_release.row
    route = await register_route(t, release, "gateway", "gateway_mcp_a2a")
    rolled = await post(t.client, CUTOVER + "/rollback", **SCOPE, purpose="gateway",
                        object_id=release.object_id, expected_revision=route.revision)
    assert rolled["release_id"] is None
    await alter_index(t, route, "object_id")
    await refused(t.client, "plan", "cutover_corrupt", release_id=release.id, period=TARGET, operations=["C01"])


@pytest.mark.parametrize("column", ["object_id", "space_id"])
async def test_release_link_survives_missing_definition_and_changed_index(enterprise, column):
    t = enterprise
    release = TallyRelease(id=new_id(), family=new_id(), version=1, actor=t.user.username, actor_id=t.actor.user_id,
                           space_id=SCOPE["space_id"], object_id="dispatches", binding_key="dispatch",
                           draft_id=new_id(), manifest={}, fingerprint=digest({}))
    t.s.add_all([release, TallyHead(family=release.family, release_id=release.id)])
    await t.s.commit()
    await register_route(t, release, "gateway", "weekly_report")
    await alter_index(t, release, column)
    denial = await refused(t.client, "plan", "cutover_active", release_id=release.id, period=TARGET, operations=["C01"])
    assert denial["fallback_blocked"] is True


async def surface_cutover(t, rel, previous):
    from app.tally.host import gateway

    key, rid = rel.row.object_id, rel.row.id
    assert previous.row.object_id == key and rel.row.space_id == SCOPE["space_id"]
    await register_legacy_metric(t, key)
    baseline = await legacy_query(t, key)
    query = dict(release_id=rid, period=TARGET, operations=["C01"])
    initial_plan = await post(t.client, "plan", **query)
    surfaces = {"gateway": ["gateway_mcp_a2a"], "attribution": ["chat_attribution", "harness_diagnostics"],
                "report": ["weekly_report"], "monitor": ["monitoring_watch"], "workflow": ["canvas_workflow"]}
    assert {item for group in surfaces.values() for item in group} == set(get_args(CutoverSurface))
    entries, decisions, current = [], [], {}

    def coordinates(purpose):
        return dict(**SCOPE, object_id=key, purpose=purpose)

    async def enable(purpose, enabled):
        prior = current.get(purpose)
        opts = dict(entry_id=prior["entry_id"], revision=prior["revision"] + 1,
                    previous_authority="tsm2") if prior else {}
        entry = await post(t.client, CUTOVER, **coordinates(purpose), enabled_surfaces=enabled, writer_authority="tsm2",
                           release_id=rid, **opts)
        assert entry["forbid_silent_fallback"] and entry["release_id"] == rid
        entries.append(entry)
        current[purpose] = entry

    async def resolve(purpose, surface, authority):
        decision = await post(t.client, CUTOVER + "/resolve", **coordinates(purpose), surface=surface)
        assert decision["allowed"] and decision["resolved_authority"] == authority
        assert decision["release_id"] == (rid if authority == "tsm2" else None)
        decisions.append(decision)

    for purpose, enabled in surfaces.items():
        await enable(purpose, enabled)
        for surface in enabled:
            await resolve(purpose, surface, "tsm2")
    listed = (await get(t.client, CUTOVER, **SCOPE))["routes"]
    assert {r["purpose"]: r for r in listed} == current
    assert not (await get(t.client, CUTOVER, **LOWER))["routes"]
    active_plan = await post(t.client, "plan", **query)
    assert canonical(active_plan) == canonical(initial_plan)
    assert active_plan == await gateway.invoke(t.s, t.actor, "plan", query)
    await refused(t.client, "plan", "cutover_active", **(query | dict(release_id=previous.row.id)))
    point = await execute_point(t, rel)
    request = dict(points=[point.id], key=new_id())
    report = await post(t.client, "reports", **request)
    assert await post(t.client, "reports", **request) == report
    deliver = f"reports/{report['id']}/deliver"
    export = await post(t.client, deliver, channel="export")
    assert export["delivery"]["record_id"] == report["id"]
    await blocked_queries(t, key, "cutover_active")

    async def blocked_surfaces(plan_code, issue_code):
        with offline(t):
            denied = await refused(t.client, "plan", plan_code, **query)
            assert denied["fallback_blocked"]
            with pytest.raises(Refusal) as failure:
                await gateway.invoke(t.s, t.actor, "plan", query)
            assert (failure.value.status, failure.value.code) == (409, plan_code)
            actions = set(await t.s.scalars(select(TallyAction.id)))
            await refused(t.client, "reports", issue_code, points=[point.id], key=new_id())
            await refused(t.client, "reports", plan_code, **request)
            await refused(t.client, deliver, issue_code, channel="export")
            assert set(await t.s.scalars(select(TallyAction.id))) == actions
            return canonical(denied)

    await enable("gateway", ["weekly_report"])
    await enable("report", ["gateway_mcp_a2a"])
    disabled_plan = await blocked_surfaces("cutover_active", "cutover_active")
    for purpose in ("gateway", "report"):
        await enable(purpose, surfaces[purpose])
    await activate(t, rel, paused=True)
    await blocked_surfaces("release_unavailable", "paused")
    await blocked_queries(t, key, "release_unavailable")
    await activate(t, previous)
    await blocked_surfaces("release_unavailable", "superseded")
    await activate(t, rel)
    assert (await post(t.client, "reports", **request))["id"] == report["id"]
    target = update(TallyCutoverRoute).where(TallyCutoverRoute.entry_id == current["attribution"]["entry_id"])
    await t.s.execute(target.values(writer_authority="legacy"))
    await t.s.commit()
    await blocked_queries(t, key, "cutover_corrupt")
    await t.s.execute(target.values(writer_authority="tsm2"))
    await t.s.commit()
    with offline(t):
        before = await sealed_records(t)
        proof = await post(t.client, f"records/{report['id']}/verify")
        assert proof["verified"]
        for purpose, entry in current.items():
            rollback = await post(t.client, CUTOVER + "/rollback", **coordinates(purpose),
                                  expected_revision=entry["revision"])
            assert rollback["rollback_routing_only"] and rollback["writer_authority"] == "legacy"
            entries.append(rollback)
            for surface in surfaces[purpose]:
                await resolve(purpose, surface, "legacy")
        assert verify_cutover_receipts_offline(entries, decisions)
        batch = (await get(t.client, PLATFORM + "audit", **SCOPE, limit=200))["events"]
        events = [e for e in batch if e["category"] == "cutover"]
        assert verify_platform_receipts_offline(events=events)["events"] == len(events)
        assert {e["entry_digest"] for e in entries} == {
            e["metadata"]["entry_digest"] for e in events if e["action"] == "set_cutover_route"
        }
        assert {d["decision_digest"] for d in decisions} <= {
            e["metadata"]["decision_digest"] for e in events if e["action"] == "resolve_cutover_route"
        }
        assert {"cutover_active", "unmapped_filter_dropped", "release_unavailable"} <= {
            e["refusal_code"] for e in events if e["outcome"] == "refused"
        }
        masked(t, events)
        assert await blocked_surfaces("cutover_active", "cutover_active") == disabled_plan
        assert await sealed_records(t) == before
        assert canonical(await post(t.client, f"records/{report['id']}/verify")) == canonical(proof)
        masked(t, proof)
    assert await legacy_query(t, key) == baseline
    stage(t, "cutover_parity", "Verified six routes and unchanged sealed records after rollback",
          point.id, report["id"])


@pytest.mark.parametrize("fmt,encoded", [
    ("wren_mdl_v1", False), ("wren_mdl_v1", True), ("dbt_metricflow_v1", False),
])
async def test_legacy_exchange_preview_without_catalog(enterprise, fmt, encoded):
    t = enterprise
    physical, column = "archived_fact_rows", "archived_row_id"
    with offline(t):
        assert not await t.s.scalar(select(DataSource.id))
        await post(t.client, POLICIES, **SCOPE, allowed_actor_ids=[t.user.id, t.reader.id])
        saved = {}
        for i, name in enumerate((physical, column, "DailyActivity")):
            if fmt == "wren_mdl_v1":
                source = {
                    "format_version": "0.9.0", "catalog": "archive", "schema": "history",
                    "models": [{"name": name, "tableReference": {"table": physical},
                                "columns": [{"name": "entry", "type": "VARCHAR", "expression": column}]}],
                }
            else:
                source = {
                    "format_version": "0.214.0", "semantic_models": [{
                        "name": name, "node_relation": {"schema_name": "history", "alias": physical},
                        "entities": [{"name": "entry", "type": "foreign", "expr": column}],
                    }],
                    "project_configuration": {"time_spine": {
                        "location": "calendar", "column_name": "business_day", "grain": "day",
                    }},
                }
            if encoded:
                # At the envelope depth limit the trace retains the canonical source JSON.
                meta = "archive"
                for _ in range(15):
                    meta = {"nested": meta}
                source["meta"] = meta
            uid = f"import_{i}"
            signed = await post(t.client, "v2/exchange/import", **SCOPE, format=fmt, exchange_id=uid, payload=source)
            assert ("source_payload_json" in signed["payload"]) is encoded
            loss, = signed["losses"]
            assert loss["feature"] == "missing_primary"
            # 751503e8 used the original model name even when it was a physical identifier.
            saved[uid] = seal_exchange_envelope(**dict(signed, losses=[dict(loss, element_path=name)])).wire()
            await t.s.execute(update(TallyExchangeRecord).where(TallyExchangeRecord.exchange_id == uid).values(
                body=saved[uid], envelope_digest=saved[uid]["envelope_digest"],
            ))
            await t.s.commit()
        reader = await access.resolve_person(t.s, uid=t.reader.id)
        async with client_for(t.sessions, reader) as client:
            records = (await get(client, "v2/exchange/records", **SCOPE))["records"]
            assert len(records) == len(saved) and physical not in str(records) and column not in str(records)
            for preview in records:
                uid = preview["exchange_id"]
                original = saved[uid]
                path = "DailyActivity" if uid == "import_2" else "losses[0]"
                assert preview["losses"] == [dict(original["losses"][0], element_path=path)]
                assert "payload" not in preview and preview["envelope_digest"] == original["envelope_digest"]
                assert (await post(client, "v2/exchange/verify", exchange_id=uid))["verified"]
        for row in await t.s.scalars(select(TallyExchangeRecord)):
            assert row.body == saved[row.exchange_id] and row.envelope_digest == row.body["envelope_digest"]


async def exchange(t, native):
    """Publish nothing. Compare two explicit null policies on the same measured fact."""
    source = native.d.wire()
    summaries = {}
    with offline(t):
        releases = set(await t.s.scalars(select(TallyRelease.id)))
        for fmt in ("dbt_metricflow_v1", "wren_mdl_v1"):
            for missing, equivalent in (("skip", True), ("reject", False)):
                # Build an authoring draft with the actual fact, grain, glossary and bindings.
                # Only the application ledger owns the approvals and the batch attestation.
                draft = DefinitionGraph(
                    lifecycle="draft_explore", object_id=native.row.object_id, name=source["name"],
                    owner=source["owner"], space_id=source["space_id"], unit=source["unit"],
                    glossary=source["glossary"], facts=source["facts"], output="left",
                    operands={"left": dict(source["operands"]["left"], missing=missing)},
                    binding=dict(facts=source["binding"]["facts"]),
                ).wire()
                options = dict(**SCOPE, format=fmt)
                exported = await post(t.client, "v2/exchange/export", **options,
                                      exchange_id="out_" + new_id(), definition=draft)
                assert exported["source_definition_digest"] == digest(draft)
                imported = await post(t.client, "v2/exchange/import", **options,
                                      exchange_id="in_" + new_id(), payload=exported["payload"])
                assert imported["source_definition_digest"] == digest(exported["payload"])
                assert imported["payload"]["source_payload"] == exported["payload"]
                for direction, envelope in (("export", exported), ("import", imported)):
                    assert envelope["direction"] == direction and envelope["format"] == fmt
                    assert envelope["format_version"] and envelope["auto_published"] is False
                    assert envelope["equivalence"] == ("full_equivalent" if equivalent else "roundtrip_only")
                    assert envelope["executable_in_tse"] == equivalent
                    if equivalent:
                        assert not envelope["losses"] and imported["payload"]["tsm_draft"] == draft
                    else:
                        assert any(loss["severity"] == "blocking" and loss["feature"] == "missing_value_policy"
                                   and loss["reason"] for loss in envelope["losses"])
                    uid = envelope["exchange_id"]
                    check = await post(t.client, "v2/exchange/verify", exchange_id=uid)
                    assert check["verified"] and check["scope"] == "offline" and not check["auto_published"]
                    assert check["envelope_digest"] == envelope["envelope_digest"]
                    assert await post(t.client, "v2/exchange/verify", envelope=envelope) == check
                    summaries[uid] = {k: v for k, v in envelope.items() if k != "payload"}
        index = (await get(t.client, "v2/exchange/records", **SCOPE))["records"]
        assert len(index) == 8 and {e["exchange_id"]: e for e in index} == summaries
        assert not (await get(t.client, "v2/exchange/records", **LOWER))["records"]
        assert set(await t.s.scalars(select(TallyRelease.id))) == releases
        masked(t, index)
    stage(t, "exchange_roundtrip", "Both formats preserved explicit null semantics or disclosed blocking loss.",
          *summaries)


async def blind_receipt(t, spec, before, after, tmp_path):
    assert datetime.fromisoformat(after["captured_at"]) > datetime.fromisoformat(before["captured_at"])
    assert after["manifest_digest"] != before["manifest_digest"]
    assert after["core_digest"] == before["core_digest"]
    assert before["files"] == after["files"]
    assert [s["stage"] for s in t.stages] == list(get_args(BlindStageKind))
    assert_http(t.calls, t.model, 13)
    assert before["core_digest"] == spec.frozen_core_digest
    # Mutate only a disposable copy. Rehash every file so the altered manifest is internally valid.
    copy = tmp_path / "drift"
    root, = before["core_roots"]
    shutil.copytree(ROOT / root, copy / root, ignore=shutil.ignore_patterns("__pycache__"))
    target = copy / root / "host/reports.py"
    original = target.read_bytes()
    target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    changed = FrozenCoreBlindRunner().snapshot_frozen_core(
        str(copy), git_commit=before["git_commit"], core_roots=[root],
    ).wire()
    assert changed["core_digest"] != before["core_digest"]
    assert sum(a != b for a, b in zip(changed["files"], before["files"], strict=True)) == 1
    receipt = seal_blind_acceptance_receipt(
        **SCOPE, receipt_id="sealed_" + new_id(), case_id=spec.case_id,
        frozen_core_digest_before=before["core_digest"], frozen_core_digest_after=after["core_digest"],
        frozen_manifest_digest_before=before["manifest_digest"], frozen_manifest_digest_after=after["manifest_digest"],
        generality_zero_core_edits=True, correctness_floor_violations=0, stages=t.stages,
        database_dialects_verified=spec.database_dialects, refusal_controls_verified=CONTROLS,
        accepted=True, executed_at=utcnow(),
    ).wire()
    bundle = dict(spec=spec.wire(), manifest_before=before, manifest_after=after, receipt=receipt)
    path = f"{RECEIPTS}/{receipt['receipt_id']}/verify"
    with offline(t):
        await refused(t.client, RECEIPTS, "blind_receipt_mismatch", **(bundle | dict(manifest_after=changed)))
        assert await post(t.client, RECEIPTS, **bundle) == receipt
        assert (await get(t.client, RECEIPTS, **SCOPE))["receipts"] == [receipt]
        assert not (await get(t.client, RECEIPTS, **LOWER))["receipts"]
        verified = await post(t.client, path)
        assert verified["verified"] and verified["scope"] == "offline" and verified["accepted"]
        assert verified["generality_zero_core_edits"] and verified["receipt_digest"] == receipt["receipt_digest"]
        masked(t, [receipt, verified])
        damaged = deepcopy(bundle)
        damaged["receipt"]["stages"][0]["masking_clean"] = False
        await t.s.execute(update(TallyBlindReceipt).where(TallyBlindReceipt.receipt_id == receipt["receipt_id"])
                          .values(body=damaged))
        await t.s.commit()
        await refused(t.client, path, "blind_receipt_mismatch")


async def saved_blind_receipt(t):
    from tests.test_tally_p5_host_blind_ui import bundle, snapshot

    data = bundle(snapshot(ROOT), snapshot(ROOT, 1))
    saved = await post(t.client, RECEIPTS, **data)
    path = f"{RECEIPTS}/{saved['receipt_id']}/verify"
    assert (await post(t.client, path))["verified"] is True
    return path


async def assert_blind_corrupt(t, path):
    await refused(t.client, path, "blind_receipt_mismatch")
    response = await t.client.get(RECEIPTS)
    assert response.status_code == 409 and response.json()["code"] == "blind_receipt_corrupt"


@pytest.mark.parametrize("change", [
    {"surface": "gateway_mcp_a2a"}, {"category": "exchange"}, {"action": "verify_blind_receipt"},
    {"outcome": "failed"}, {"outcome": "refused", "refusal_code": "missing_obligation"},
])
async def test_blind_receipt_requires_a_successful_save_event(enterprise, change):
    t = enterprise
    with offline(t):
        path = await saved_blind_receipt(t)
        event = (await t.s.scalars(select(TallyAuditEvent))).one()
        altered = seal_audit_event(**(event.body | change))
        # The event's own seal and index agree. Its meaning no longer proves a save.
        for key in ("surface", "category", "action", "outcome", "event_digest"):
            setattr(event, key, getattr(altered, key))
        event.body = altered.wire()
        await t.s.commit()
        await assert_blind_corrupt(t, path)


@pytest.mark.parametrize("enterprise", ["sqlite"], indirect=True)
@pytest.mark.parametrize("raw", [b'{"broken', '{"broken":"测试'.encode("utf-8")[:-1]], ids=["truncated", "split_utf8"])
@pytest.mark.parametrize("target", ["tally_blind_receipts", "tally_audit_events", "dbt_metricflow_v1", "wren_mdl_v1"])
async def test_sqlite_unreadable_stored_artifact(enterprise, raw, target):
    t = enterprise
    with offline(t):
        if target.startswith("tally_"):
            path = await saved_blind_receipt(t)
            table = target
        else:
            table = "tally_exchange_records"
            version = "0.9.0" if target == "wren_mdl_v1" else "0.214.0"
            await post(t.client, "v2/exchange/import", **SCOPE, exchange_id="broken", format=target,
                       payload={"format_version": version})
            assert (await post(t.client, "v2/exchange/verify", exchange_id="broken"))["verified"]
        await t.s.execute(text(f"UPDATE {table} SET body = CAST(:raw AS TEXT)"), {"raw": raw})
        await t.s.commit()
        stored = (await t.s.execute(text(f"SELECT typeof(body), CAST(body AS BLOB) FROM {table}"))).one()
        assert stored == ("text", raw)
        if table == "tally_exchange_records":
            await refused(t.client, "v2/exchange/verify", "exchange_mismatch", exchange_id="broken")
            response = await t.client.get("v2/exchange/records", params=SCOPE)
            assert response.status_code == 409 and response.json()["code"] == "exchange_mismatch"
        else:
            await assert_blind_corrupt(t, path)


ACCEPTED = [
    ("tsm2-phase1-accepted", "81dd2e89", "tae.graph/2.0.0"),
    ("tsm2-phase2-accepted", "3951213c", "tae.graph/2.2.0"),
    ("tsm2-phase3-accepted", "b3d232fe", "tae.graph/3.0.0"),
    ("tsm2-phase4-accepted", "99dd71e5", "tae.investigation/4.0.0"),
]


def write_investigation(edition):
    """Run inside the Phase 4 export, saving both public and private canonical bytes."""
    import json
    from pathlib import Path

    import aiosqlite
    from app.db.models_tally import TallyMaterial, TallyRecord
    from app.tally.host import investigation_v4
    from tests.test_tally_p4_host_api_ui import ROOT, InvestigationHost

    assert Path(investigation_v4.__file__).resolve().is_relative_to(Path.cwd().resolve())

    def save(name, value):
        Path(name).write_bytes(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())

    class Writer(InvestigationHost):
        async def emit(self):
            result = await self.post(ROOT, **self.request_v4())
            assert result["investigation"]["stopping_reason"] == "confirmed"
            save("public.json", result)
            row = await self.s.get(TallyRecord, result["id"])
            assert row.body["method_manifest"]["edition"] == edition
            save("original.json", row.body)
            material = await self.s.get(TallyMaterial, row.id)
            wire = json.loads(json.dumps(row.body["investigation"]))
            for probe in wire["probes"]:
                probe["events"] = material.content["events"][probe["probe_id"]]
            save("envelope.json", wire)
            await self.s.commit()
            async with self.s.bind.connect() as conn, aiosqlite.connect("application.db") as dest:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.backup(dest)

    Writer("emit").debug()


def archived_writer(directory, tag, commit, edition):
    # The historical analysis generator is shared only with the earlier compatibility suite.
    from tests.test_tally_p4_e2e_integration import write_accepted_record

    revision = subprocess.check_output(["git", "rev-parse", f"{tag}^{{commit}}"], cwd=ROOT, text=True).strip()
    assert revision.startswith(commit)
    archive = directory / "writer.tar"
    subprocess.run(["git", "archive", "-o", str(archive), revision, "backend/app", "backend/tests",
                    "packages/harness/src"], cwd=ROOT, check=True)
    with tarfile.open(archive) as files:
        files.extractall(directory, filter="data")
    for item in directory.rglob("*"):
        if item.is_file() and not item.is_symlink():
            item.chmod(0o444)
    writer = write_investigation if edition.startswith("tae.investigation/") else write_accepted_record
    script = inspect.getsource(writer) + f"\n{writer.__name__}({edition!r})"
    env = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "LANG") if name in os.environ}
    env.update(PYTHONPATH=os.pathsep.join(["backend", "packages/harness/src"]),
               AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_DATA_DIR=str(directory / "data"))
    subprocess.run([sys.executable, "-B", "-c", script], cwd=directory, env=env, timeout=120, check=True)


@pytest.mark.parametrize("tag,commit,edition", ACCEPTED, ids=[row[0] for row in ACCEPTED])
async def test_accepted_tag_replay(tag, commit, edition, tmp_path, monkeypatch):
    with TemporaryDirectory(dir=tmp_path) as tmp:
        directory = Path(tmp)
        await asyncio.to_thread(archived_writer, directory, tag, commit, edition)
        expected = (directory / "original.json").read_bytes()
        original = json.loads(expected)
        assert original["method_manifest"]["edition"] == edition
        uid = original["id"]
        investigation = edition.startswith("tae.investigation/")
        path = f"{INVESTIGATIONS if investigation else 'v2/records'}/{uid}"
        monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
        if not investigation:
            # Observe the real verification computation, including displayed rows and claims.
            method = "_analyze_v3" if edition == "tae.graph/3.0.0" else "_analyze_v2"
            analyze, recomputed = getattr(service, method), []

            def capture(*args, **kwargs):
                result = analyze(*args, **kwargs)
                recomputed.append(result)
                return result

            monkeypatch.setattr(service, method, capture)
        app_db = create_async_engine(f"sqlite+aiosqlite:///file:{directory / 'application.db'}?mode=ro&uri=true")
        sessions = async_sessionmaker(app_db, expire_on_commit=False)
        try:
            with connections(app_db) as opened:
                async with sessions() as s:
                    actor = await access.resolve_person(s, uid=original["actor_id"])
                    async with client_for(sessions, actor) as client:
                        check = await post(client, path + "/verify")
                        assert check["verified"] and check["edition"] == edition
                        row = await s.get(TallyRecord, uid)
                        assert row.fingerprint == digest(original) and canonical(row.body) == expected
                        if investigation:
                            assert canonical(await get(client, path)) == (directory / "public.json").read_bytes()
                            plan = full_envelope(row, await s.get(TallyMaterial, uid))
                            assert canonical(plan.wire()) == (directory / "envelope.json").read_bytes()
                        else:
                            actual, = recomputed
                            assert {"claims", "analysis", "displayed_rows"} <= actual.keys()
                            assert canonical(row.body | actual) == expected
            assert opened == []
        finally:
            await app_db.dispose()
