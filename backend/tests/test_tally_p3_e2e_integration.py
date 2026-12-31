"""Phase 3 from authorized model input to signed releases and sealed HTTP replay.

SQLite runs by default. TALLY_P2_POSTGRES_URL and TALLY_P2_MYSQL_URL opt into
the same cases on dedicated writable databases via the Phase 2 fixture.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

import httpx2
import pytest
from app.api import tally as api
from app.core.config import settings
from app.data import table_versions
from app.db.base import new_id, utcnow
from app.db.models import DataSource, SourceSnapshot, User
from app.db.models_tally import (
    TallyAction,
    TallyDependencyEdge,
    TallyPin,
    TallyRecord,
    TallyRegistration,
)
from app.tally.contracts import Refusal, digest
from app.tally.host import (
    access,
    agent,
    governance,
    learn_reextract,
    learn_registration,
    learn_signing,
    learning,
    records,
    service,
    trials,
)
from app.tally.tae.analysis import analyze_v3
from app.tally.tse.composite import execute_composite_request, verify_composite_replay
from app.tally.tsm.knowledge import metric_catalog, semantic_projection
from app.tally.tsm.metrics import resolve_dag
from app.tally.v2_contracts import (
    EDITION_V3,
    AxisRejection,
    CommonWatermarkClosure,
    ExecutionRequestV2,
    ExecutionResultV2,
    MethodRejection,
)
from fastapi import FastAPI
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests import test_tally_p3_active_learning_composite as models
from tests import test_tally_p3_tse_composite_complex as tse
from tests.test_tally_learning_runtime import task as task  # noqa: PLC0414
from tests.test_tally_m1_registration import packet_command
from tests.test_tally_p2_e2e_integration import post, register_tables
from tests.test_tally_p2_host_bitemporal_ui import WINDOW, PhaseTwoFixture
from tests.test_tally_p2_tse_temporal_multifact import db as db  # noqa: PLC0414
from tests.test_tally_r4_guard_models import wire as wire  # noqa: PLC0414
from tests.test_tally_v2_e2e_unified import BASE, CHANNEL, REGION, TARGET
from tests.test_tally_v2_w1_protocol import setup_model

AXES = {"private_region": "地区", "private_channel": "渠道"}
FACT = {"table": "T1", "fact_id": "ledger", "day": "private_day", "keys": ["private_key"]}
CONTROL = {"table": "T2", "day": "private_date", "count": "private_count"}
LOCAL = "按已发布的收入与本地成本金额相加，按地区和渠道分组。"


@contextmanager
def business_connections(session):
    """Observe real SQLAlchemy connections, including new per-dispatch engines."""
    opened = []
    app_engine = session.get_bind()

    def observe(conn):
        if conn.engine is not app_engine:
            opened.append(conn.dialect.name)

    event.listen(Engine, "engine_connect", observe)
    try:
        yield opened
    finally:
        event.remove(Engine, "engine_connect", observe)


@contextmanager
def offline(session):
    with business_connections(session) as opened:
        yield
    assert opened == []


def api_client(session, principal):
    """Mount the real routes and refusal handler against the disposable application DB."""
    from app.main import tally_refusal

    app = FastAPI()
    app.include_router(api.router)
    app.add_exception_handler(Refusal, tally_refusal)
    app.dependency_overrides[api.current_principal] = lambda: principal
    app.dependency_overrides[api.get_session] = lambda: session
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test/api/tally/v2/")


@pytest.fixture
async def host(task, monkeypatch):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    task.s.add_all(
        [User(username="publisher", role="admin", kind="person"), User(username="auditor", role="user", kind="person")]
    )
    await task.s.commit()
    task.p = await access.resolve_person(task.s, name="publisher")
    task.reader = await access.resolve_person(task.s, name="auditor")
    assert not task.reader.at_least("builder")
    async with api_client(task.s, task.reader) as client:
        task.client = client
        yield task


def ledger_statements():
    # Revenue rises from 120 to 150, costs fall from 60 to 30. In the sum
    # the two East channels move by +50 and -50 despite the flat marginal.
    return (
        """CREATE TABLE {returns} (private_day DATE, private_key INTEGER,
            private_region VARCHAR(8), private_channel VARCHAR(8),
            private_revenue INTEGER, private_cost INTEGER)""",
        """INSERT INTO {returns} VALUES
            ('2026-01-01',1,'East','web',30,15), ('2026-01-01',2,'East','web',30,15),
            ('2026-01-01',3,'East','shop',30,15), ('2026-01-01',4,'East','shop',30,15),
            ('2026-01-02',5,'East','web',60,10), ('2026-01-02',6,'East','web',60,10),
            ('2026-01-02',7,'East','shop',15,5), ('2026-01-02',8,'East','shop',15,5),
            ('2026-01-03',9,'East','web',30,30), ('2026-01-03',10,'East','shop',30,30)""",
        "CREATE TABLE {returns_n} (private_date DATE, private_count INTEGER)",
        "INSERT INTO {returns_n} VALUES ('2026-01-01',4), ('2026-01-02',4), ('2026-01-03',2)",
    )


async def ledger(s, db):
    await db.execute(*ledger_statements())
    return await register_tables(s, db, "returns", "returns_n")


async def publish(t, study, *, local):
    uid = study["id"]
    row = await learning.study(t.s, t.p, uid)
    await learn_signing.authenticate(t.s, row)
    proposal = row.state["proposal"]
    packet = await learn_registration.build_review_packet(
        t.s,
        t.p,
        uid,
        learn_registration.PacketRequest(
            revision=study["revision"], variant_index=0, period=WINDOW, batch=CONTROL if local else None
        ),
    )
    projection = semantic_projection(proposal, fact_controls=packet.fact_controls)
    assert packet.achieved_assurance == "L2" and packet.semantic_projection == projection
    assert set(packet.fact_controls) == ({"ledger"} if local else set())
    cmd = packet_command(packet).model_copy(update={"fact_controls": packet.fact_controls})
    signed = await learn_registration.register_v2(t.s, t.p, cmd)
    reg = await t.s.scalar(select(TallyRegistration).where(TallyRegistration.study_id == uid))
    assert reg.status == "pending_trial" and not signed["progress"]["can_submit"]
    trial = await trials.trial(t.s, t.p, uid, trials.Trial(revision=signed["revision"], request_id=new_id()))
    await t.s.refresh(reg)
    assert trial["progress"]["can_submit"], trial["progress"]["verification"]
    await learn_signing.authenticate(t.s, await learning.study(t.s, t.p, uid))
    assert reg.status == "active" and reg.sealed_trial_id == trial["resources"]["action"]
    draft = await trials.decide(
        t.s,
        t.p,
        uid,
        trials.Decision(
            revision=trial["revision"],
            request_id=new_id(),
            basis="已核对批次与公式",
            index=0,
            independent=False,
            readers=[t.reader.username],
        ),
    )
    for step in ("model", "binding"):
        await governance.review(t.s, t.p, draft.id, step=step, reason="核准", fingerprint=draft.fingerprint)
    release = await governance.publish(t.s, t.p, draft.id)
    evidence = release.d.provenance["evidence"]["registration"]
    assert evidence["id"] == reg.id and evidence["sealed_trial_id"] == reg.sealed_trial_id
    assert evidence["semantic_projection"] == release.d.provenance["semantic_projection"] == projection.wire()
    assert release.d.lifecycle == "published" and release.d.assurance.minimum_publish_level == "L2"
    return release


async def leaf(t, sources, name, field, previous=None):
    text = f"按地区和渠道汇总{name}，按业务日核对实收笔数。"
    raw = {
        "name": name,
        "unit": "元",
        "fact": FACT,
        "axes": AXES,
        "variants": [{"meaning": name, "quote": text, "left": {"op": "sum", "field": field}}],
    }
    if previous:
        tables = await learning.tables(t.s, sources, t.p)
        study = await learning.save(
            t.s,
            t.p,
            None,
            dict(
                object=previous.row.object_id,
                previous=previous.row.id,
                base={},
                zone="UTC",
                tables=tables,
                materials=text,
                authorship="manual",
                **learning.validate_proposal(raw, tables, text),
            ),
        )
    else:
        study = await learning.begin_manual(
            t.s, t.p, learning.ManualStudy(zone="UTC", materials=text, sources=sources, proposal=raw)
        )
    return await publish(t, study, local=True)


def margin():
    raw = models.candidate()
    (variant,) = raw["variants"]
    # Distinct nodes for the two occurrences test aliasing by pinned release,
    # independent of ordinary DAG reuse of a single formula node.
    nodes = variant["formulas"]
    nodes.insert(2, {"node_id": "sales", "op": "metric_ref", "metric_ref": "M1"})
    nodes[-1]["inputs"][1] = "sales"
    return raw


def hybrid():
    raw = models.candidate()
    raw.update(name="合计金额", unit="元", fact=FACT, axes=AXES)
    raw["grounding"]["claims"][0]["quote"] = LOCAL
    (variant,) = raw["variants"]
    variant.update(
        quote=LOCAL,
        meaning="两项金额合计",
        left={"op": "sum", "field": "private_cost", "unit": "元"},
        formulas=[
            {"node_id": "revenue", "op": "metric_ref", "metric_ref": "M1"},
            {"node_id": "total", "op": "add", "inputs": ["revenue", "left"]},
        ],
        output="total",
    )
    return raw


async def learn(t, wire, raw, releases, sources=()):
    model = t.prov.default_model
    text = raw["variants"][0]["quote"]
    blind = deepcopy(raw)
    blind["variants"][0]["formulas"].reverse()
    start = len(wire.requests)
    wire.responses.extend(models.response("prompt_validated", model, item) for item in [raw, blind] * 2)
    study = await learning.begin(
        t.s,
        t.p,
        learning.Begin(
            zone="UTC",
            materials=text,
            consent=t.body.consent,
            sources=list(sources),
            published_metrics=[r.row.id for r in releases],
            request_id=new_id(),
        ),
    )
    for turn in range(2):
        if turn:
            study = await learning.respond(
                t.s,
                t.p,
                study["id"],
                learning.Continue(
                    revision=study["revision"],
                    request_id=new_id(),
                    consent=t.body.consent,
                    answer_kind="fact",
                    response='附候选副本 PRIVATE_COPY "metric_ref":"M1"',
                ),
            )
        state, event_data, usage = await models.opened(t, study)
        assert learn_reextract.verify(event_data, usage)
        record = state["independent_extraction"]
        assert record["protocol"] == "tally.independent/3" and record["status"] == "compared"
        assert record["semantic_projection"] == [semantic_projection(state["proposal"]).combined_digest] * 2
        assert record["withheld"] == list(range(turn))
        assert [item["path"] for item in learn_reextract.review(state)["pending"]] == (["answers[0]"] if turn else [])
        assert len(wire.requests) == start + 2 * (turn + 1)
        primary, review = [json.loads(req.content) for req in wire.requests[-2:]]
        assert primary["model"] == review["model"] == model
        assert ("PRIVATE_COPY" in str(primary)) == bool(turn)
        assert all(str(req.url) == f"{t.prov.base_url}/chat/completions" for req in wire.requests[-2:])
        assert all(m["http_status"] == 200 for m in usage["models"]) and not usage["reads"]
        if model == models.DEEPSEEK:
            assert primary["enable_thinking"] is review["enable_thinking"] is False
        else:
            assert "enable_thinking" not in primary and "enable_thinking" not in review
        assert len(review["messages"]) == 2
        context = json.loads(review["messages"][-1]["content"])
        assert context["answers"] == [] and context["materials"] == text
        assert context["published_metrics"] == {
            f"M{i}": {"name": r.d.name, "unit": r.d.unit, "assurance_level": "L2"} for i, r in enumerate(releases, 1)
        }
        assert raw["variants"][0]["meaning"] not in str(review) and "PRIVATE_COPY" not in str(review)
        assert all(r.row.id not in str(review) and r.row.fingerprint not in str(review) for r in releases)
    # A direct host trial must enforce the same composite registration gate
    # as the API and cannot treat a hybrid as an unsigned local observation.
    async with t.sessions() as session:
        request = trials.Trial(revision=study["revision"], request_id=new_id())
        with offline(session), pytest.raises(Refusal) as unregistered:
            await learning.manual_trial(session, t.p, study["id"], request, trials.evaluate)
        assert unregistered.value.code == "registration_missing"
    parent = await publish(t, study, local=bool(sources))
    for name, node in parent.d.formulas.items():
        if pin := node.metric_ref:
            leaf = next(r.row for r in releases if r.row.id == pin.release_id)
            assert parent.row.manifest["metric_refs"][name] == pin.release_id
            assert (pin.object_id, pin.version, pin.fingerprint) == (leaf.object_id, leaf.version, leaf.fingerprint)
    edges = list(
        await t.s.scalars(
            select(TallyDependencyEdge.upstream_id).where(
                TallyDependencyEdge.upstream_kind == "release",
                TallyDependencyEdge.downstream_kind == "release",
                TallyDependencyEdge.downstream_id == parent.row.id,
                TallyDependencyEdge.relation == "derives_from",
            )
        )
    )
    assert sorted(edges) == sorted(r.row.id for r in releases)
    return parent


async def configure(t, model):
    t.prov.base_url = "http://127.0.0.1:1234/v1" if model == models.QWEN else "https://deepseek.invalid/v1"
    await setup_model(t, model, "prompt_validated")
    hint = "none" if model == models.QWEN else "enable_thinking"
    t.prov.extra = dict(t.prov.extra, reasoning_hint=hint)
    await t.s.commit()
    await t.s.refresh(t.prov)
    t.body.consent.destination = agent.destination(t.prov)


@pytest.mark.parametrize("model", [models.DEEPSEEK, models.QWEN])
async def test_published_composites(host, db, wire, model):
    t = host
    sources = await ledger(t.s, db)
    revenue = await leaf(t, sources, "收入", "private_revenue")
    cost = await leaf(t, sources, "成本", "private_cost")
    await configure(t, model)
    pure = await learn(t, wire, margin(), [revenue, cost])
    mixed = await learn(t, wire, hybrid(), [revenue], sources)
    assert not pure.d.facts and mixed.d.facts
    assert not wire.responses and len(wire.requests) == 8
    await check_composites(t, db, sources, revenue, cost, pure, mixed)


def reader_safe(data, db, sources):
    public = json.dumps(data, ensure_ascii=False).lower()
    for forbidden in (
        *AXES,
        FACT["day"],
        *FACT["keys"],
        CONTROL["day"],
        CONTROL["count"],
        "private_revenue",
        "private_cost",
        "private_copy",
        "select ",
        " from ",
        "password",
        "secret",
        "authorization:",
        "bearer ",
        "postgresql://",
        "mysql://",
        "sqlite://",
        "replay_material",
        "full_partitions",
        '"sql"',
        '"source_id"',
        *db.tables.values(),
        *(src.source_id for src in sources),
    ):
        if forbidden in public:
            pytest.fail(f"Reader received a private field or value ({forbidden})")
    password = (db.url.password or "").lower()
    if password and (json.dumps(password) in public or f":{password}@" in public):
        pytest.fail("Reader received a database credential")


async def verify(t, *results):
    with offline(t.s):
        for result in results:
            proof = await post(t.client, f"records/{result['id']}/verify")
            assert proof["verified"] and proof["id"] == result["id"] and proof["edition"] == EDITION_V3
            assert proof["scope"] == "sealed_execution_results"
            assert "committed_result_digest" in proof["checks"]


async def parity(t, db, sources, q):
    with offline(t.s):
        plan = await post(t.client, "plan", **q.wire())
    with business_connections(t.s) as opened:
        pushed = await post(t.client, "execute", request=q.wire(), plan_id=plan["plan_id"], key=new_id())
    assert opened == [{"postgres": "postgresql"}.get(db.dialect, db.dialect)] * (2 if q.reference_period else 1)
    reference = await service.execute_v2(t.s, t.reader, q, key=new_id(), force_reference_engine=True)
    reader_safe([plan, pushed, reference], db, sources)
    assert pushed["parent_total"] == reference["parent_total"]
    assert pushed["displayed_rows"] == reference["displayed_rows"]
    assert pushed["analysis"]["edition"] == reference["analysis"]["edition"] == EDITION_V3
    copies = []
    for result, engine in ((pushed, "sql_pushdown"), (reference, "python_exact_ref")):
        record = await t.s.get(TallyRecord, result["id"])
        action = await t.s.get(TallyAction, record.action_id)
        full = record.body["results"]
        assert (
            records.result_digest(full)
            == result["committed_result_digest"]
            == (action.consumed["execution"]["committed_result_digest"])
        )
        assert action.consumed["queries"] <= q.query_budget
        for side in full.values():
            leaves = {**side["child_results"], **side.get("hybrid_local_results", {})}
            for child in leaves.values():
                replay = child["replay_material"]
                assert replay["decision"]["engine"] == engine
                assert set(replay["source_dialects"].values()) == {db.dialect}
        copies.append(full)
    left, right = copies
    for side in left:
        a, b = left[side], right[side]
        assert CommonWatermarkClosure.model_validate(a["watermark_closure"]) == (
            CommonWatermarkClosure.model_validate(b["watermark_closure"])
        )
        for k in ("child_results", "hybrid_local_results"):
            assert a.get(k, {}).keys() == b.get(k, {}).keys()
            for rid in a.get(k, {}):
                identical(a[k][rid], b[k][rid])
        identical(a["parent_result"], b["parent_result"])
    await verify(t, pushed, reference)
    return pushed, left


def identical(left, right):
    for key in ("parent_total", "parent_operands", "full_partitions", "displayed_rows", "hidden_net"):
        assert left[key] == right[key]


async def check_composites(t, db, sources, revenue, cost, pure, mixed):
    for release, total, previous in ((pure, "4/5", "1/2"), (mixed, "180", "180")):
        q = ExecutionRequestV2(
            release_id=release.row.id, period=TARGET, reference_period=BASE, groups=[CHANNEL], query_budget=12
        )
        result, full = await parity(t, db, sources, q)
        assert result["parent_total"] == total
        assert full["reference"]["parent_result"]["parent_total"] == previous
        closure = result["watermark_closure"]
        assert closure["common_watermark"] is None and closure["minimum_achieved_level"] == "L2"
        target = full["target"]
        assert len(target["parent_result"]["full_partitions"]) == 2
        if release is pure:
            assert set(target["child_results"]) == {revenue.row.id, cost.row.id}
            assert result["reused_child_aliases"] == {f"{pure.row.id}:sales": revenue.row.id}
            assert target["parent_result"]["replay_material"]["metric_ref_values"] == {
                "sales": "150",
                "revenue": "150",
                "cost": "30",
            }
            assert set(closure["incomplete_watermarks"]) == {revenue.row.id, cost.row.id}
            assert not target.get("hybrid_local_results")
        else:
            assert set(target["child_results"]) == {revenue.row.id}
            assert target["hybrid_local_results"][mixed.row.id]["parent_operands"] == {"left": "30"}
            assert closure["parent_has_local_facts"] and closure.get("parent_local_watermark") is None
            assert closure["parent_local_achieved_level"] == "L2"
            assert set(closure["incomplete_watermarks"]) == {mixed.row.id, revenue.row.id}


def write_historical():
    """Run only in an isolated archive of the accepted writer, with its own imports."""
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
            result = await service.execute_v2(self.s, self.actor, q, key=new_id())
            record = await self.s.get(TallyRecord, result["id"])
            Path("original.json").write_text(
                json.dumps(record.body, sort_keys=True, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
            )
            await self.s.commit()
            async with self.s.bind.connect() as conn, aiosqlite.connect("application.db") as dest:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.backup(dest)

    # The fixture removes its fact database on cleanup. Only the application
    # DB and the bytes sealed by the original writer cross the process boundary.
    Writer("emit").debug()


def emit_record(tmp_path, commit):
    root = Path(__file__).resolve().parents[2]
    if subprocess.run(["git", "cat-file", "-e", commit], cwd=root, check=False, capture_output=True).returncode:
        pytest.skip(f"Fetch accepted history {commit} to run the historical writer")
    archive = tmp_path / "writer.tar"
    subprocess.run(
        ["git", "archive", "-o", str(archive), commit, "backend/app", "backend/tests", "packages/harness/src"],
        cwd=root,
        check=True,
    )
    with tarfile.open(archive) as files:
        files.extractall(tmp_path, filter="data")
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "TMPDIR", "AGENTLAB_SECRET_KEY"}}
    env.update(
        PYTHONPATH=os.pathsep.join(["backend", "packages/harness/src"]),
        AGENTLAB_DISABLE_DOTENV="1",
        AGENTLAB_DATA_DIR=str(tmp_path / "data"),
    )
    subprocess.run(
        [sys.executable, "-c", inspect.getsource(write_historical) + "\nwrite_historical()"],
        env=env,
        cwd=tmp_path,
        check=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("commit", "edition"),
    [
        ("81dd2e895ec176051f303222d5d94a77f20778ff", "tae.graph/2.0.0"),
        ("3951213c3200581ec08e1c0405a7cf47884688d8", "tae.graph/2.2.0"),
    ],
)
async def test_accepted_writer_offline_replay(tmp_path, monkeypatch, commit, edition):
    await asyncio.to_thread(emit_record, tmp_path, commit)
    expected = (tmp_path / "original.json").read_bytes()
    original = json.loads(expected)
    assert original["method_manifest"]["edition"] == original["analysis"]["edition"] == edition
    assert ("drilldown" in original["analysis"]["views"]["C07"]) == (edition == "tae.graph/2.2.0")
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/application.db")
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            with offline(s):
                actor = await access.resolve_person(s, uid=original["actor_id"])
                async with api_client(s, actor) as client:
                    check = await post(client, f"records/{original['id']}/verify")
                assert check["verified"] and check["edition"] == edition
                row = await s.get(TallyRecord, original["id"], populate_existing=True)
                assert row.fingerprint == digest(original)
                # Compare actual re-computation, including claims and display,
                # against the original serialized envelope, without rewriting it.
                rel = await access.authorize(s, actor, row.release_id, historical=True)
                results = {k: ExecutionResultV2.model_validate(v) for k, v in row.body["results"].items()}
                request = ExecutionRequestV2.model_validate(row.body["request"])
                replay = service._analyze_v2(
                    service._wrapper(rel),
                    None,
                    request,
                    results,
                    row.body["disabled"],
                    row.body["trust_label"],
                    edition,
                )
                assert list(replay) == check["checks"]
                assert (
                    json.dumps(row.body | replay, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
                    == expected
                )
    finally:
        await engine.dispose()


async def manual_composite(t, raw, releases, sources=(), *, previous=None, minimum=1):
    """An author-selected policy or revision, through the same signed packet as model proposals."""
    uid = previous.row.object_id if previous else "m_" + new_id()
    catalog = await learning.published_metrics(t.s, t.p, [r.row.id for r in releases], object_id=uid, zone="UTC")
    text = raw["variants"][0]["quote"]
    tables = await learning.tables(t.s, list(sources), t.p) if sources else {}
    clean = {k: v for k, v in raw.items() if k != "grounding"}
    state = dict(
        object=uid,
        tables=tables,
        materials=text,
        authorship="manual",
        zone="UTC",
        published_metrics=catalog,
        min_group_size=minimum,
        **learning.validate_proposal(clean, tables, text, metric_refs=metric_catalog(catalog)),
    )
    if previous:
        state.update(previous=previous.row.id, base={})
    return await publish(t, await learning.save(t.s, t.p, None, state), local=bool(sources))


def addition(unit="元"):
    text = "按相同期间与分组口径计算两项的合计值。"
    return {
        "name": "合计",
        "unit": unit,
        "axes": {},
        "variants": [
            {
                "meaning": "两个指标求和",
                "quote": text,
                "output": "total",
                "formulas": [
                    {"node_id": "a", "op": "metric_ref", "metric_ref": "M1"},
                    {"node_id": "b", "op": "metric_ref", "metric_ref": "M2"},
                    {"node_id": "total", "op": "add", "inputs": ["a", "b"]},
                ],
            }
        ],
    }


def goal_request(release, goal, **changes):
    return {
        "request": dict(
            release_id=release.row.id, period=TARGET.wire(), reference_period=BASE.wire(), query_budget=32, **changes
        ),
        "goal": {"goal": goal, "comparing": True},
    }


async def planned(t, body, *, discover=False):
    with offline(t.s):
        plan = await post(t.client, "plan-analysis", **body)
    assert plan["edition"] == EDITION_V3
    options = {"search": {"max_candidates": 3}, "cancellation_budget": 1} if discover else {}
    result = await post(
        t.client, "discover" if discover else "execute", **body, plan_id=plan["plan_id"], key=new_id(), **options
    )
    assert result["analysis"]["edition"] == EDITION_V3
    assert result["analysis_plan"] == plan["analysis_plan"]
    assert result["axis_discovery"] == plan["axis_discovery"]
    await verify(t, result)
    return plan, result


async def test_linked_margin_and_nonadditive_child(host, db):
    t = host
    sources = await ledger(t.s, db)
    revenue = await leaf(t, sources, "收入", "private_revenue")
    cost = await leaf(t, sources, "成本", "private_cost")
    pure = await manual_composite(t, margin(), [revenue, cost])
    body = goal_request(pure, "formula_decompose", groups=[CHANNEL])
    plan, value = await planned(t, body)
    selected = {s["method_id"] for s in plan["analysis_plan"]["selected_steps"]}
    assert {"linked_shapley", "member_drilldown"} <= selected
    reasons = [MethodRejection.model_validate(r) for r in plan["analysis_plan"]["rejected_methods"]]
    assert any(r.method_id == "shapley" and r.code == "linked_players" for r in reasons)
    view = value["analysis"]["views"]["C07"]
    assert view["method"] == "formula.linked_shapley/1"
    assert view["states"] == ["1/2", "4/5"] and view["evaluations"] == 2
    assert view["states_hash"] == digest(view["states"])
    (group,) = view["linked_player_groups"]
    assert group["member_nodes"] == ["gross", "sales"]
    assert group["shared_primitives"] == [f"{revenue.row.id}:left"]
    assert value["reused_child_aliases"] == {f"{pure.row.id}:sales": revenue.row.id}
    drill = view["drilldown"]
    assert {tuple(r["members"]) for r in drill["rows"]} == {("web",), ("shop",)}
    for table in view, drill:
        assert table["check"] == "verified" and table["delta"] == table["total"] == "30"
        assert sum(Fraction(row["net"]) for row in table["rows"]) == 30

    # A nested ratio is not additive. Only the top-level replacement is certified.
    raw = addition("%")
    raw["variants"][0]["formulas"][1]["metric_ref"] = "M1"
    nested = await manual_composite(t, raw, [pure])
    query = goal_request(nested, "formula_decompose", groups=[CHANNEL])
    query["goal"]["preferred_methods"] = ["member_drilldown"]
    preview, answer = await planned(t, query)
    assert any(
        r["method_id"] == "member_drilldown" and r["code"] == "nonadditive_input"
        for r in preview["analysis_plan"]["rejected_methods"]
    )
    analysis = answer["analysis"]
    assert analysis["status"] == "partial" and analysis["missing"] == ["member_drilldown"]
    parent = analysis["views"]["C07"]
    assert parent["check"] == "verified" and parent["delta"] == parent["total"] == "60"
    assert "drilldown" not in parent and parent["drilldown_issue"]["code"] == "nonadditive_input"
    reader_safe([value, plan, preview, answer], db, sources)


async def test_global_discovery_and_version_scoped_reuse(host, db):
    t = host
    sources = await ledger(t.s, db)
    revenue = await leaf(t, sources, "收入", "private_revenue")
    mixed = await manual_composite(t, hybrid(), [revenue], sources, minimum=2)
    assert mixed.d.policy.min_group_size == 2
    body = goal_request(mixed, "multi_dim_discover")
    plan, value = await planned(t, body, discover=True)
    assert set(plan["groups"]) == {REGION, CHANNEL}
    rejected = [AxisRejection.model_validate(r) for r in plan["axis_discovery"]["rejected_axes"]]
    assert any(r.term_id == access.logical_id("private_cost") and r.code == "not_dimension" for r in rejected)
    search = value["search"]
    assert search["search_scope"] == "global" and search["marginal_cancellation_reserved"] == 1
    assert not search["complete"] and "已检查范围内" in search["scope_disclosure"]
    assert search["visited"] == 3 and search["unvisited_axes"]
    assert "因果" in search["scope_disclosure"]
    assert search["coverage"]["union"] == search["coverage"]["uncovered"] == "0"
    (marginal,) = [c for c in search["candidates"] if c["reserved_for_cancellation"]]
    assert marginal["predicate"] == {REGION: "East"} and marginal["global_net"] == "0"
    assert marginal["abs_upper_bound"] == "100" and marginal["cancellation_ratio"] == "1"
    pair = [c for c in search["candidates"] if len(c["predicate"]) == 2]
    assert {c["predicate"][CHANNEL]: c["global_net"] for c in pair} == {"web": "50", "shop": "-50"}
    assert all(c["support"] == [2, 2] and c["rank"] == 1 for c in pair)

    mask = {"limit": 1, "include_hidden_summary": False}
    _, capped = await planned(t, goal_request(mixed, "multi_dim_discover", display=mask), discover=True)
    assert capped["search"]["candidates"] == [marginal] and len(capped["displayed_rows"]) == 1
    assert capped["search"]["visited"] == search["visited"] and capped["search"]["search_scope"] == "global"
    assert "certified_cells" not in json.dumps(capped)
    mask = mask | {"filters": [{"dimension": CHANNEL, "members": ["web"]}]}
    narrow = goal_request(mixed, "multi_dim_discover", display=mask)
    masked_plan, masked = await planned(t, narrow, discover=True)
    for copy in (masked["search"], masked["analysis"]["views"]["C08"]):
        assert "certified_cells" not in copy and copy["coverage"] is None
        assert copy["candidates"] == [c for c in pair if c["global_net"] == "50"]
        for key in (
            "visited",
            "eligible",
            "searched_axes",
            "unvisited_axes",
            "search_scope",
            "marginal_cancellation_reserved",
            "scope_disclosure",
        ):
            assert copy[key] == search[key]
    row = await t.s.get(TallyRecord, masked["id"])
    assert row.body["search"]["certified_cells"] == search["certified_cells"]
    assert len(masked["displayed_rows"]) == 1 and "shop" not in json.dumps(masked)

    same = dict(body, reuse_record_ids=[value["id"]])
    with offline(t.s):
        preview, reused = await planned(t, same, discover=True)
        read = preview["analysis_plan"]["selected_steps"][0]
        assert read["estimated_cost"] == 0 and {o["side"] for o in read["reused_observations"]} == {
            "target",
            "reference",
        }
        for observation in read["reused_observations"]:
            assert observation["release_fingerprint"] == mixed.row.fingerprint
            assert observation["groups"] == plan["groups"]
            for key in ("source_pins_digest", "actor_domain"):
                assert observation[key] == plan["analysis_plan"][key]
        assert reused["search"] == search
        action = await t.s.get(TallyAction, reused["action_id"])
        assert action.consumed["queries"] == 0
        limited = await post(t.client, "plan-analysis", **dict(body, goal=dict(body["goal"], max_plan_nodes=1)))
        assert not limited["analysis_plan"]["complete"] and limited["analysis_plan"]["unexplored_branches"]

    # The same object and physical source, genuinely re-published under a new version.
    revised = await manual_composite(t, hybrid(), [revenue], sources, previous=mixed, minimum=2)
    assert revised.row.object_id == mixed.row.object_id and revised.row.version == mixed.row.version + 1
    other = dict(same, request=dict(body["request"], release_id=revised.row.id))
    with offline(t.s):
        different = await post(t.client, "plan-analysis", **other)
    assert not any(s["reused_observations"] for s in different["analysis_plan"]["selected_steps"])
    assert different["analysis_plan"]["selected_steps"][0]["estimated_cost"] == 2
    reader_safe([plan, value, capped, masked_plan, masked, preview, reused, limited, different], db, sources)

    with offline(t.s):
        private = dict(other, goal=dict(body["goal"], groups=["private_channel"]))
        denied = await t.client.post("plan-analysis", json=private)
        assert denied.status_code == 422 and denied.json()["code"] == "private_label"
        reader_safe(denied.json(), db, sources)

    # Both cells on day three have only one observation. D cannot waive the policy.
    small = goal_request(revised, "multi_dim_discover", display=mask)
    small["request"]["period"] = {"start": "2026-01-03", "end": "2026-01-04"}
    denied = await t.client.post("discover", json=dict(small, key=new_id()))
    assert denied.status_code == 422 and denied.json()["code"] == "small_group"
    reader_safe(denied.json(), db, sources)


def forgeries(results):
    """Target individual fields on both sides, including undisplayed cells."""
    for side, value in results.items():
        for section in ("child_results", "hybrid_local_results", "parent_result"):
            entries = [()] if section == "parent_result" else [(k,) for k in value.get(section, {})]
            for entry in entries:
                obj = value[section][entry[0]] if entry else value[section]
                prefix = (side, section, *entry)
                yield (*prefix, "parent_total")
                for operand in obj["parent_operands"]:
                    yield (*prefix, "parent_operands", operand)
                for partition in ("full_partitions", "displayed_rows"):
                    for i, cell in enumerate(obj[partition]):
                        yield from cell_fields((*prefix, partition, i), cell)
                if obj["hidden_net"]:
                    yield from cell_fields((*prefix, "hidden_net"), obj["hidden_net"])
        for key in value["parent_result"]["replay_material"]["metric_ref_values"]:
            yield (side, "parent_result", "replay_material", "metric_ref_values", key)
        closure = value["watermark_closure"]
        yield (side, "watermark_closure", "common_watermark")
        if closure.get("parent_has_local_facts"):
            yield (side, "watermark_closure", "parent_local_watermark")
        for i in range(len(closure["dependencies"])):
            yield (side, "watermark_closure", "dependencies", i, "parent_total")
            yield (side, "watermark_closure", "dependencies", i, "latest_closed_watermark")


def cell_fields(prefix, cell):
    for name in ("value", "contribution"):
        if name in cell:
            yield (*prefix, name)
    for field in ("operands", "metric_ref_values"):
        for operand in cell.get(field, {}):
            yield (*prefix, field, operand)


async def reject_changes(t, result):
    row = await t.s.get(TallyRecord, result["id"])
    original = row.body

    async def reject(changed):
        # Allow the record and its own digest to agree. Only the independent
        # action/commit attestation should still know the original result.
        changed["committed_result_digest"] = records.result_digest(changed["results"])
        assert changed["committed_result_digest"] != original["committed_result_digest"]
        row.body, row.fingerprint = changed, digest(changed)
        await t.s.commit()
        refused = await t.client.post(f"records/{row.id}/verify")
        assert refused.status_code == 409 and refused.json()["code"] == "result_mismatch"

    with offline(t.s):
        for path in forgeries(original["results"]):
            changed = deepcopy(original)
            target = changed["results"]
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = "2026-01-05T00:00:00Z" if path[-1].endswith("watermark") else "99"
            await reject(changed)

        if not original["request"]["groups"]:
            changed = deepcopy(original)
            full = changed["results"]["target"]
            parent = full["parent_result"]
            assert parent["parent_total"] == "120" and not parent["full_partitions"]
            for pin, amount in zip(full["watermark_closure"]["dependencies"], ["90", "30"], strict=True):
                child = full["child_results"][pin["release_id"]]
                assert child["parent_total"] == child["parent_operands"]["left"] == "60"
                pin["parent_total"] = child["parent_total"] = child["parent_operands"]["left"] = amount
                node = pin["referenced_nodes"][0].split(":")[-1]
                parent["replay_material"]["metric_ref_values"][node] = amount
                parent["replay_material"]["child_digests"][pin["release_id"]] = digest(child)
            await reject(changed)

            # Even a rewritten action receipt cannot replace the original commit event.
            action = await t.s.get(TallyAction, row.action_id)
            initial = action.consumed
            forged = deepcopy(initial)
            forged["execution"].update(
                committed_result_digest=changed["committed_result_digest"],
                record_fingerprint=row.fingerprint,
                sides={"target": digest(full)},
            )
            action.consumed = forged
            await t.s.commit()
            refused = await t.client.post(f"records/{row.id}/verify")
            assert refused.status_code == 422 and refused.json()["code"] == "action_mismatch"
            action.consumed = initial
        row.body, row.fingerprint = original, digest(original)
        await t.s.commit()
    await verify(t, result)


async def test_sealed_ungrouped_redistribution_and_masked_hybrid(host, db):
    t = host
    sources = await ledger(t.s, db)
    revenue = await leaf(t, sources, "收入", "private_revenue")
    cost = await leaf(t, sources, "成本", "private_cost")
    total = await manual_composite(t, addition(), [revenue, cost])
    mixed = await manual_composite(t, hybrid(), [revenue], sources)
    for q in (
        {"release_id": total.row.id, "period": {"start": "2026-01-03", "end": "2026-01-04"}},
        {
            "release_id": mixed.row.id,
            "period": TARGET.wire(),
            "reference_period": BASE.wire(),
            "groups": [CHANNEL],
            "display": {"limit": 1},
        },
    ):
        result = await post(t.client, "execute", request=q, key=new_id())
        await verify(t, result)
        await reject_changes(t, result)


N = 10_003


async def test_large_batched_host_replay(host, db):
    t = host
    sources = await ledger(t.s, db)
    rows = [(f"G{i % 13}", 100 + i % 31, 1 + i % 17) for i in range(N)]
    for start in range(0, N, 512):
        batch = ",".join(
            f"('2026-01-04',{i},'{group}','web',{rev},{cost})"
            for i, (group, rev, cost) in enumerate(rows[start : start + 512], start)
        )
        await db.execute("INSERT INTO {returns} VALUES " + batch)
    await db.execute(f"INSERT INTO {{returns_n}} VALUES ('2026-01-04',{N})")
    revenue = await leaf(t, sources, "收入", "private_revenue")
    cost = await leaf(t, sources, "成本", "private_cost")
    pure = await manual_composite(t, margin(), [revenue, cost])
    mixed = await manual_composite(t, hybrid(), [revenue], sources)

    def expected(subset):
        rev = sum(r for _, r, _ in subset)
        expenses = sum(c for _, _, c in subset)
        return str(Fraction(rev - expenses, rev)), str(rev + expenses)

    for i, release in enumerate((pure, mixed)):
        q = ExecutionRequestV2(
            release_id=release.row.id,
            period={"start": "2026-01-04", "end": "2026-01-05"},
            groups=[REGION],
            query_budget=6,
            display={"limit": 1},
        )
        result, full = await parity(t, db, sources, q)
        assert result["parent_total"] == expected(rows)[i] and len(result["displayed_rows"]) == 1
        parent = full["target"]["parent_result"]
        assert {r[REGION]: r["value"] for r in parent["full_partitions"]} == {
            group: expected([r for r in rows if r[0] == group])[i] for group in {r[0] for r in rows}
        }
        material = parent["replay_material"]
        assert sorted(material["composite_support"].values()) == [N, N]
        assert [r["rows"] for r in material["dependency_queries"]] == [1, 1, 14] * 2


@pytest.mark.parametrize("earlier", [True, False], ids=["earlier", "absent"])
async def test_complex_hybrid_watermark_and_replay(host, db, earlier):
    # The learning wire accepts sum/count and dated controls. Exercise richer
    # V2 IR at the host's TSE entry with its real catalog, actor and W1 resolver.
    await tse._settlements(db)
    await db.execute("DELETE FROM {orders}", "DELETE FROM {orders_n}")
    stamp = db.stamp("2026-01-03 04:00:00")
    rows = [(i % 3 + 1, f"G{i % 7}", i % 19, 47 if i % 3 == 2 else i % 71) for i in range(N)]
    for start in range(0, N, 512):
        batch = ",".join(
            f"('2026-01-0{day}',{i},'{group}','v{tag}',{amount},{stamp})"
            for i, (day, group, tag, amount) in enumerate(rows[start : start + 512], start)
        )
        await db.execute("INSERT INTO {orders} (d,k,region,channel,amount,known) VALUES " + batch)
    await db.execute("INSERT INTO {orders_n} SELECT d,COUNT(*) FROM {orders} GROUP BY d")
    sources = await register_tables(host.s, db, "orders", "orders_n", "returns_n")
    stats = tse._definition(db, tse._op("distinct", "channel"), tse._op("avg"), tse._op("min"), tse._op("max"))
    stats = tse._closed(db, stats, later=True)
    local = tse._definition(db, tse._op("latest"))
    if earlier:
        local = tse._closed(db, local)
    for graph in stats, local:
        graph.binding.facts["orders"].source_id = sources[0].source_id
        graph.assurance.batch_controls[0].source_id = sources[0].source_id
    child = tse._release("stats", stats)
    root = tse._parent("combined", {"child": child}, tse._formula("out", "add", "child", "latest"), local=local)
    dag = resolve_dag(root, {"stats": child})
    q = tse.request(release_id=root.release_id, as_of=tse.AS_OF, query_budget=6, display={"limit": 1})

    def expected(subset):
        amounts = [a for _, _, _, a in subset]
        return {
            "distinct": str(len({tag for _, _, tag, _ in subset})),
            "avg": str(Fraction(sum(amounts), len(amounts))),
            "min": str(min(amounts)),
            "max": str(max(amounts)),
        }

    results = []
    for reference in False, True:
        full = await execute_composite_request(
            host.s, host.reader, dag, q, force_reference_engine=reference, row_budget=2 * N + 10
        )
        results.append(full)
        counts = [r["rows"] for r in full.parent_result.replay_material["dependency_queries"]]
        assert counts == [3, 1, N if reference else 8, 3, 1 if earlier else 3, N]
        summary = full.child_results["stats"]
        latest = full.hybrid_local_results["combined"]
        assert summary.parent_operands == expected(rows) and latest.parent_operands == {"latest": "47"}
        assert Fraction(full.parent_result.parent_total) == sum(map(Fraction, expected(rows).values())) + 47
        assert summary.replay_material["decision"]["engine"] == ("python_exact_ref" if reference else "sql_pushdown")
        assert latest.replay_material["decision"]["engine"] == ("python_exact_ref" if reference else "hybrid_streaming")
        assert len(summary.full_partitions) == 7 and len(full.parent_result.displayed_rows) == 1
        for cell in summary.full_partitions:
            assert cell["operands"] == expected([r for r in rows if r[1] == cell["region"]])
        closure = full.watermark_closure
        assert closure.parent_has_local_facts and closure.parent_local_achieved_level == "L2"
        assert closure.dependencies[0].latest_closed_watermark == datetime(2026, 1, 4, 1, tzinfo=UTC)
        mark = datetime(2026, 1, 3, 22, 30, tzinfo=UTC) if earlier else None
        assert closure.common_watermark == closure.parent_local_watermark == mark
        assert closure.incomplete_watermarks == ([] if earlier else [root.release_id])
        with offline(host.s):
            verify_composite_replay(full, q)
            analysis = analyze_v3(root, q, full)
            assert analysis["status"] == "complete" and analysis["edition"] == EDITION_V3
    native, exact = results
    assert native.watermark_closure == exact.watermark_closure
    identical(native.parent_result.wire(), exact.parent_result.wire())
    identical(native.child_results["stats"].wire(), exact.child_results["stats"].wire())
    identical(native.hybrid_local_results["combined"].wire(), exact.hybrid_local_results["combined"].wire())
    await db.execute("UPDATE {orders} SET amount=48 WHERE k=2")
    for reference in False, True:
        with pytest.raises(Refusal) as ambiguous:
            await execute_composite_request(host.s, host.reader, dag, q, force_reference_engine=reference)
        assert ambiguous.value.code == "ambiguous_latest"


async def test_only_live_diamond_retains_superseded_snapshots(host, wire, tmp_path, monkeypatch):
    t = host
    monkeypatch.setattr(settings, "data_dir", tmp_path / "store")
    store = PhaseTwoFixture()
    store.s, store.immutable = t.s, True

    async def upload():
        fact, rows, batch, counts = ledger_statements()
        facts = await store.database((fact + ";" + rows).format(returns="private_ledger"), ["private_ledger"])
        controls = await store.database((batch + ";" + counts).format(returns_n="private_control"), ["private_control"])
        return facts + controls

    original = await upload()
    revenue = await leaf(t, original, "收入", "private_revenue")
    cost = await leaf(t, original, "成本", "private_cost")
    await configure(t, models.QWEN)
    pure = await learn(t, wire, margin(), [revenue, cost])
    query = {"release_id": pure.row.id, "period": TARGET.wire(), "groups": [CHANNEL]}
    value = await post(t.client, "execute", request=query, key=new_id())
    assert value["parent_total"] == "4/5"
    assert not table_versions.tally_v2_snapshots(pure.row.manifest["definition"])

    # Move both leaf heads onto independent sources. Only the live parent
    # reaches the old fact and dated control, even after all trial pins expire.
    replacement = await upload()
    for old, field in ((revenue, "private_revenue"), (cost, "private_cost")):
        new = await leaf(t, replacement, old.d.name, field, previous=old)
        assert new.row.family == old.row.family and new.row.version == 2
    await t.s.execute(update(TallyPin).values(expires_at=utcnow()))
    await t.s.commit()
    live = [m async for m in table_versions._tally_live_manifests(t.s)]
    assert {m["release_id"] for m in live if m["version"] == 1} == {pure.row.id, revenue.row.id, cost.row.id}
    pins = table_versions.tally_v2_snapshots(revenue.row.manifest["definition"])
    assert len(pins) == 2
    for choice in original:
        source = await t.s.get(DataSource, choice.source_id)
        bound = source.current_snapshot_id
        assert bound in pins
        versions = []
        for i in range(table_versions.SNAPSHOT_KEEP + 2):
            version = await table_versions.publish_upload(t.s, source, f"unrelated\n{i}\n".encode(), "new.csv")
            versions.append(version.snapshot_id)
        await table_versions.gc(t.s)
        expired = await t.s.get(SourceSnapshot, versions[0], populate_existing=True)
        assert expired.retired_at and not Path(expired.db_path).exists()
        retained = await table_versions.resolve_source(t.s, source, bound)
        assert retained.snapshot_id == bound and Path(retained.database).is_file()
    await verify(t, value)
