"""Chapter 12 and the Phase 5 HTTP boundary against the real app DB and sealed service doubles."""
from __future__ import annotations

from contextlib import AsyncExitStack
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import tally as api
from app.db.base import Base
from app.db.models import DataSource, Group, GroupMember, User
from app.db.models_tally_v5 import TallyAuditEvent, TallyBlindReceipt, TallyExchangeRecord, TallyTenantPolicy
from app.tally.contracts import Refusal, digest
from app.tally.host import access
from app.tally.host.blind_acceptance import FrozenCoreBlindRunner
from app.tally.v2_contracts import (
    AuditMetricEvent, BlindAcceptanceReceipt, BlindAcceptanceRunner, BlindEnterpriseCaseSpec, BlindStageKind,
    FrozenCoreManifest, SemanticExchangeEnvelope, seal_audit_event, seal_blind_acceptance_receipt, seal_cutover_decision,
    seal_cutover_entry, seal_exchange_envelope, seal_job_receipt, seal_tenant_policy,
)
from tests.test_tally_p3_e2e_integration import api_client, offline

NOW = datetime(2026, 1, 1, tzinfo=UTC)
COMMIT = "a" * 40
SCOPE = {"tenant_id": "TenantA", "space_id": "Workspace"}
SNAPSHOT = "blind-acceptance/snapshot"
RECEIPTS = "blind-acceptance/receipts"
VERIFY = RECEIPTS + "/blindA/verify"
CUTOVER = "platform/cutover"
POLICIES = "platform/tenants/policies"
EXCHANGE = {"format": "dbt_metricflow_v1", "exchange_id": "exchangeA", **SCOPE}


@pytest.fixture
def core(tmp_path):
    repo = tmp_path / "repo"
    folder = repo / "backend/app/tally"
    folder.mkdir(parents=True)
    (folder / "z.py").write_bytes(b"0123")
    (folder / "prompts").mkdir()
    (folder / "prompts/a.txt").write_bytes("复核".encode())
    (folder / "__pycache__").mkdir()
    for name in ("ignored.pyc", "ignored.pyo", ".DS_Store", "__pycache__/unused.py"):
        (folder / name).write_bytes(b"ignored")
    return repo


def snapshot(core, second=0):
    return FrozenCoreBlindRunner().snapshot_frozen_core(
        str(core), git_commit=COMMIT, core_roots=["backend/app/tally"], captured_at=NOW + timedelta(seconds=second),
    )


def bundle(before, after, *, accepted=True, **changes):
    stages = list(get_args(BlindStageKind))
    spec = BlindEnterpriseCaseSpec(
        **SCOPE, case_id="caseA", unseen_domain_tag="unknown", frozen_core_digest=before.core_digest,
        database_dialects=["sqlite", "postgresql", "mysql"], required_stages=stages,
        expected_refusal_controls=["missing", "unmapped"],
    )
    receipt = seal_blind_acceptance_receipt(**{
        **SCOPE, "case_id": spec.case_id, "receipt_id": "blindA",
        "frozen_core_digest_before": before.core_digest, "frozen_core_digest_after": after.core_digest,
        "frozen_manifest_digest_before": before.manifest_digest, "frozen_manifest_digest_after": after.manifest_digest,
        "generality_zero_core_edits": before.core_digest == after.core_digest,
        "database_dialects_verified": spec.database_dialects, "refusal_controls_verified": spec.expected_refusal_controls,
        "stages": [dict(stage=name, passed=True, offline_verify_passed=True, zero_business_db_opens_on_verify=True,
                        masking_clean=True, record_ids=["record_" + name], detail="验证完成") for name in stages],
        "correctness_floor_violations": 0, "accepted": accepted, "executed_at": NOW, **changes,
    })
    return dict(receipt=receipt.wire(), spec=spec.wire(), manifest_before=before.wire(), manifest_after=after.wire())


def test_real_snapshot_is_deterministic_and_protocol_compatible(core):
    runner = FrozenCoreBlindRunner()
    assert isinstance(runner, BlindAcceptanceRunner)
    before, after = snapshot(core), snapshot(core, 1)
    assert before.core_digest == after.core_digest and before.manifest_digest != after.manifest_digest
    assert [item.relative_path for item in before.files] == [
        "backend/app/tally/prompts/a.txt", "backend/app/tally/z.py",
    ]
    for item in before.files:
        content = (core / item.relative_path).read_bytes()
        assert (item.byte_size, item.sha256) == (len(content), sha256(content).hexdigest())
    # Root order and overlap never alter file ordering or count files twice.
    roots = ["backend/app/tally/z.py", "backend/app/tally"]
    manifests = [runner.snapshot_frozen_core(str(core), git_commit=COMMIT, core_roots=value, captured_at=NOW)
                 for value in (roots, roots[::-1])]
    assert manifests[0] == manifests[1] and manifests[0].files == before.files
    data = bundle(before, after)
    assert runner.verify_receipt_offline(**data).accepted
    receipt = BlindAcceptanceReceipt.model_validate(data["receipt"])
    spec = BlindEnterpriseCaseSpec.model_validate(data["spec"])
    before.files[0].sha256 = "0" * 64
    with pytest.raises(Refusal) as error:
        runner.verify_receipt_offline(receipt, spec=spec, manifest_before=before, manifest_after=after)
    assert (error.value.status, error.value.code) == (409, "blind_receipt_mismatch")


@pytest.mark.parametrize("file", ["prompts/a.txt", "z.py"])
def test_one_changed_byte_rejects_accepted_but_permits_a_sealed_negative_verdict(core, file):
    before = snapshot(core)
    path = core / "backend/app/tally" / file
    path.write_bytes(b"x" + path.read_bytes()[1:])
    after = snapshot(core, 1)
    assert before.core_digest != after.core_digest
    runner = FrozenCoreBlindRunner()
    data = bundle(before, after, accepted=False)
    assert not runner.verify_receipt_offline(**data).accepted
    data["receipt"] = bundle(before, before)["receipt"]
    with pytest.raises(Refusal) as error:
        runner.verify_receipt_offline(**data)
    assert error.value.status == 409
    data["receipt"].update(frozen_core_digest_after=after.core_digest,
                           frozen_manifest_digest_after=after.manifest_digest)
    with pytest.raises(Refusal, match="盲验"):
        runner.verify_receipt_offline(**data)


@pytest.mark.parametrize("field,value", [
    ("case_id", "OtherCase"), ("tenant_id", "tenantA"), ("space_id", "other"),
    ("frozen_core_digest_before", "b" * 64), ("frozen_core_digest_after", "c" * 64),
    ("frozen_manifest_digest_before", "d" * 64), ("frozen_manifest_digest_after", "e" * 64),
    ("database_dialects_verified", ["sqlite"]), ("refusal_controls_verified", ["unmapped"]), ("stages", None),
])
def test_otherwise_sealed_receipt_does_not_override_case_or_snapshot(core, field, value):
    data = bundle(snapshot(core), snapshot(core, 1))
    if field == "stages":
        value = data["receipt"]["stages"][:-1]
    patch = {field: value}
    if field.startswith("frozen_core"):
        patch.update(generality_zero_core_edits=False, accepted=False)
    data["receipt"] = seal_blind_acceptance_receipt(**{**data["receipt"], **patch}).wire()
    with pytest.raises(Refusal) as error:
        FrozenCoreBlindRunner().verify_receipt_offline(**data)
    assert (error.value.status, error.value.code) == (409, "blind_receipt_mismatch")


@pytest.mark.parametrize("field", ["passed", "offline_verify_passed", "zero_business_db_opens_on_verify", "masking_clean"])
def test_accepted_cannot_omit_stage_guards_even_if_digest_is_recomputed(core, field):
    data = bundle(snapshot(core), snapshot(core, 1))
    receipt = data["receipt"]
    receipt["stages"][0][field] = False
    receipt.pop("receipt_digest")
    receipt["receipt_digest"] = digest(["tally.blind_receipt/5.0.0", receipt])
    with pytest.raises(Refusal) as error:
        FrozenCoreBlindRunner().verify_receipt_offline(**data)
    assert error.value.status == 409


@pytest.fixture
async def host(monkeypatch, core):
    monkeypatch.setenv("AGENTLAB_AUTH_MODE", "local")
    monkeypatch.setattr(api, "_P5_REPO_ROOT", core)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with AsyncExitStack() as stack:
        stack.push_async_callback(engine.dispose)
        tables = [User, Group, GroupMember, DataSource, TallyAuditEvent, TallyTenantPolicy,
                  TallyBlindReceipt, TallyExchangeRecord]
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[model.__table__ for model in tables])
        s = await stack.enter_async_context(async_sessionmaker(engine, expire_on_commit=False)())
        t = SimpleNamespace(s=s, core=core)
        for name, role in (("builder", "builder"), ("admin", "admin"), ("reader", "user"),
                           ("outsider", "user"), ("other_builder", "builder")):
            s.add(User(id=name, username=name, role=role))
        await s.commit()
        for name in ("builder", "admin", "reader", "outsider", "other_builder"):
            actor = await access.resolve_person(s, uid=name)
            setattr(t, name, await stack.enter_async_context(api_client(s, actor)))
        t.rule = seal_tenant_policy(**SCOPE, allowed_actor_ids=["builder", "reader"])
        s.add(TallyTenantPolicy(**SCOPE, actor_id="admin", body=t.rule.wire(), policy_digest=t.rule.policy_digest))
        await s.commit()
        yield t


async def test_blind_http_save_scope_and_verify_are_offline(host):
    t = host
    with offline(t.s):
        result = await t.builder.post(SNAPSHOT, json={"git_commit": COMMIT})
        before = FrozenCoreManifest.model_validate(result.raise_for_status().json())
        after = FrozenCoreBlindRunner().snapshot_frozen_core(
            str(t.core), git_commit=before.git_commit, core_roots=before.core_roots,
            captured_at=before.captured_at + timedelta(seconds=1),
        )
        assert before.core_digest == after.core_digest and before.manifest_digest != after.manifest_digest
        data = bundle(before, after)
        saved = (await t.builder.post(RECEIPTS, json=data)).raise_for_status().json()
        assert saved == data["receipt"] and saved["accepted"]
        assert (await t.builder.post(RECEIPTS, json=data)).status_code == 409
        row = await t.s.scalar(select(TallyBlindReceipt))
        audit = await t.s.scalar(select(TallyAuditEvent))
        assert row.body == data
        assert AuditMetricEvent.model_validate(audit.body).metadata["body_digest"] == digest(data)
        for client in (t.admin, t.reader):
            assert (await client.get(RECEIPTS, params=SCOPE)).json() == {"receipts": [saved]}
            assert (await client.get(RECEIPTS, params={"tenant_id": "tenantA"})).json() == {"receipts": []}
            assert (await client.get(RECEIPTS, params={"space_id": "other"})).json() == {"receipts": []}
            result = await client.post(VERIFY)
            assert result.status_code == 200
            assert result.json() == dict(verified=True, scope="offline", receipt_id="blindA", case_id="caseA",
                                         accepted=True, generality_zero_core_edits=True,
                                         frozen_core_digest=before.core_digest, receipt_digest=saved["receipt_digest"])
        assert (await t.outsider.get(RECEIPTS)).json() == {"receipts": []}
        assert (await t.outsider.get(RECEIPTS, params=SCOPE)).status_code == 403
        assert (await t.outsider.post(VERIFY)).status_code in (403, 404)
        assert (await t.other_builder.post(RECEIPTS, json=data)).status_code == 403


@pytest.mark.parametrize("order", ["reused", "reversed", "same_instant"])
@pytest.mark.parametrize("stored", [False, True], ids=["save", "verify"])
async def test_blind_receipts_require_two_strictly_ordered_captures(host, order, stored):
    t = host
    before, after = snapshot(t.core), snapshot(t.core, 1)
    if order == "same_instant":
        other = FrozenCoreBlindRunner().snapshot_frozen_core(
            str(t.core), git_commit=COMMIT, core_roots=before.core_roots,
            captured_at=before.captured_at.astimezone(timezone(timedelta(hours=8))),
        )
        assert other.manifest_digest != before.manifest_digest
        data = bundle(before, other)
    else:
        data = bundle(before, before) if order == "reused" else bundle(after, before)
    (t.core / "backend/app/tally/z.py").write_bytes(b"changed")
    with offline(t.s):
        if stored:
            # Reproduce a pre-fix record with matching receipt, indexes and audit seal.
            (await t.builder.post(RECEIPTS, json=bundle(before, after))).raise_for_status()
            row = await t.s.scalar(select(TallyBlindReceipt))
            row.body = data
            row.receipt_digest = data["receipt"]["receipt_digest"]
            row.frozen_manifest_digest = data["manifest_before"]["manifest_digest"]
            event = await t.s.scalar(select(TallyAuditEvent))
            metadata = {"receipt_digest": row.receipt_digest, "body_digest": digest(data)}
            audit = seal_audit_event(**dict(event.body, metadata=metadata))
            event.body, event.event_digest = audit.wire(), audit.event_digest
            await t.s.commit()
            response = await t.reader.post(VERIFY)
        else:
            response = await t.builder.post(RECEIPTS, json=data)
        assert response.status_code == 409 and response.json()["code"] == "blind_receipt_mismatch"
        assert response.json()["message"] == "执行前后的冻结核心快照必须具有严格递增的采集时间与独立快照摘要。"


async def test_snapshot_rejects_escapes_missing_files_and_noncanonical_paths(host):
    t = host
    outside = t.core.parent / "outside"
    outside.mkdir()
    (outside / "a").write_bytes(b"x")
    (t.core / "link").symlink_to(outside, target_is_directory=True)
    (t.core / "backend/nested").symlink_to(outside / "a")
    (t.core / "empty").mkdir()
    for root in ("../", "/etc", "backend/../outside", "backend//app", "backend/./app", "backend ",
                 "backend\\app", "backend/", ".", "", "link", "link/a", "backend", "backend/nested", "C:/tmp"):
        response = await t.builder.post(SNAPSHOT, json={"git_commit": COMMIT, "core_roots": [root]})
        assert response.status_code == 422 and str(outside) not in response.text, root
    response = await t.builder.post(SNAPSHOT, json={"git_commit": COMMIT, "repo_root": str(outside)})
    assert response.status_code == 422
    for roots in ([], ["empty"], ["missing"], ["backend/app", "missing"]):
        response = await t.builder.post(SNAPSHOT, json={"git_commit": COMMIT, "core_roots": roots})
        assert response.status_code == 422 and response.json()["code"] == "empty_core_snapshot"


async def test_untrusted_bundle_is_refused_before_persistence(host):
    t = host
    data = bundle(snapshot(t.core), snapshot(t.core, 1))
    for key, field in (("manifest_before", "core_digest"), ("manifest_after", "manifest_digest"),
                       ("receipt", "receipt_digest"), ("spec", "frozen_core_digest")):
        changed = deepcopy(data)
        changed[key][field] = "0" * 64
        response = await t.builder.post(RECEIPTS, json=changed)
        assert response.status_code == 409 and response.json()["code"] == "blind_receipt_mismatch"
    data["receipt"]["stages"][0]["detail"] = "SELECT hidden FROM internal"
    data["receipt"] = seal_blind_acceptance_receipt(**data["receipt"]).wire()
    response = await t.builder.post(RECEIPTS, json=data)
    assert response.status_code == 422 and response.json()["code"] == "private_label" and "hidden" not in response.text
    assert not await t.s.scalar(select(TallyBlindReceipt)) and not await t.s.scalar(select(TallyAuditEvent))


@pytest.mark.parametrize("change", ["digest", "body", "spec", "manifest", "index", "audit", "failed_audit"])
async def test_blind_storage_corruption_fails_closed(host, change):
    t = host
    data = bundle(snapshot(t.core), snapshot(t.core, 1))
    (await t.builder.post(RECEIPTS, json=data)).raise_for_status()
    row = await t.s.scalar(select(TallyBlindReceipt))
    if change == "digest":
        row.receipt_digest = "f" * 64
    elif change == "index":
        row.accepted = False
    elif change == "audit":
        (await t.s.scalar(select(TallyAuditEvent))).event_digest = "f" * 64
    elif change == "failed_audit":
        event = await t.s.scalar(select(TallyAuditEvent))
        audit = seal_audit_event(**dict(event.body, outcome="failed"))
        event.outcome, event.body, event.event_digest = audit.outcome, audit.wire(), audit.event_digest
    else:
        modified = deepcopy(row.body)
        if change == "spec":
            modified["spec"]["unseen_domain_tag"] = "changed"
        elif change == "manifest":
            modified["manifest_after"]["files"][0]["sha256"] = "b" * 64
        else:
            modified["receipt"]["stages"][0]["detail"] = "changed"
        row.body = modified
    await t.s.commit()
    with offline(t.s):
        response = await t.reader.post(VERIFY)
        assert response.status_code == 409 and response.json()["code"] == "blind_receipt_mismatch"
        response = await t.reader.get(RECEIPTS)
        assert response.status_code == 409 and response.json()["code"] == "blind_receipt_corrupt"


@pytest.mark.parametrize("name,legacy,expected", [
    ("p_0b09055381_parcel_sla", False, "models[0]"),
    ("p_0b09055381_parcel_sla", True, "losses[0]"),
    ("DailyActivity", False, "DailyActivity"),
    ("Other_Table", False, "losses[0]"),
    ("Other_Column", False, "losses[0]"),
    ("Other_Source", False, "losses[0]"),
])
async def test_real_wren_reader_screens_paths_without_rewriting_signed_envelopes(host, name, legacy, expected):
    physical = "p_0b09055381_parcel_sla"
    payload = {
        "format_version": "0.9.0", "catalog": "warehouse", "schema": "views",
        "models": [{"name": name, "tableReference": {"table": physical},
                    "columns": [{"name": "event", "type": "VARCHAR", "expression": "raw_event"}]}],
        "meta": {"for_model": "preserve this value"},
    }
    with offline(host.s):
        response = await host.builder.post("exchange/import", json={
            **SCOPE, "format": "wren_mdl_v1", "exchange_id": "wrenA", "payload": payload,
        })
        signed = response.raise_for_status().json()
        assert signed["payload"]["source_payload"] == payload
        assert signed["losses"][0]["element_path"] == ("models[0]" if name == physical else name)
        row = (await host.s.scalars(select(TallyExchangeRecord))).one()
        if legacy:
            # The pre-masking adapter sealed a physical model name into this path.
            signed = seal_exchange_envelope(**dict(signed, losses=[dict(signed["losses"][0], element_path=name)])).wire()
            row.body, row.envelope_digest = signed, signed["envelope_digest"]
        host.s.add(DataSource(id="other_source", name="Catalog", kind="sqlite", schema_cache={"tables": {
            physical: {"columns": []}, "other_table": {"columns": [{"name": "other_column"}]},
        }}))
        await host.s.commit()
        for data in ({"exchange_id": "wrenA"}, {"envelope": signed}):
            proof = (await host.reader.post("exchange/verify", json=data)).raise_for_status().json()
            assert proof["verified"] and proof["envelope_digest"] == signed["envelope_digest"]
        preview, = (await host.reader.get("exchange/records", params=SCOPE)).raise_for_status().json()["records"]
        assert "payload" not in preview and physical not in str(preview)
        assert preview["losses"] == [dict(signed["losses"][0], element_path=expected)]
        assert preview["losses"][0]["feature"] == "missing_primary"
        await host.s.refresh(row)
        assert row.body == signed and row.envelope_digest == signed["envelope_digest"]


class ExchangeDouble:
    """Match the synchronous adapter seam while exercising real envelope seals and persistence."""
    @staticmethod
    def export_semantic_definition(fmt, definition, *, exchange_id, tenant_id, space_id):
        return seal_exchange_envelope(
            format=fmt, format_version="1", exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id,
            direction="export", source_definition_digest=digest(definition), equivalence="full_equivalent",
            executable_in_tse=True, payload=definition,
        )

    @staticmethod
    def import_semantic_payload(fmt, payload, *, exchange_id, tenant_id, space_id):
        return seal_exchange_envelope(
            format=fmt, format_version="1", exchange_id=exchange_id, tenant_id=tenant_id, space_id=space_id,
            direction="import", source_definition_digest=digest(payload), equivalence="roundtrip_only",
            executable_in_tse=False, payload=payload, losses=[{
                "element_path": "element", "feature": "constraint", "severity": "blocking",
                "reason": "需要治理复核", "affected_operations": ["C01"],
            }],
        )

    @staticmethod
    def verify_exchange_offline(envelope):
        return SemanticExchangeEnvelope.model_validate(envelope)


@pytest.fixture
def exchange(host, monkeypatch):
    monkeypatch.setattr(api, "_p5_exchange", lambda: ExchangeDouble)
    return host


async def test_exchange_seals_both_directions_and_verifies_inline_and_stored_offline(exchange):
    t = exchange
    payload = {" value ": " raw ", "value": 2}
    with offline(t.s):
        body = dict(**EXCHANGE, definition=payload)
        saved = (await t.builder.post("exchange/export", json=body)).raise_for_status().json()
        assert saved == ExchangeDouble.export_semantic_definition(
            EXCHANGE["format"], payload, exchange_id="exchangeA", **SCOPE
        ).wire()
        assert (await t.builder.post("exchange/export", json=body)).status_code == 409
        imported = (await t.builder.post("exchange/import", json={
            **SCOPE, "format": "wren_mdl_v1", "exchange_id": "exchangeB", "payload": payload,
        })).raise_for_status().json()
        assert imported["payload"] == payload and imported["losses"][0]["severity"] == "blocking"
        assert not imported["auto_published"] and not imported["executable_in_tse"]
        assert (await t.builder.post("exchange/import", json=dict(**EXCHANGE, payload=payload))).status_code == 409
        for envelope in (saved, imported):
            for method in ({"exchange_id": envelope["exchange_id"]}, {"envelope": envelope}, envelope):
                response = await t.reader.post("exchange/verify", json=method)
                assert response.status_code == 200
                assert response.json() == dict(verified=True, scope="offline", exchange_id=envelope["exchange_id"],
                                               envelope_digest=envelope["envelope_digest"], auto_published=False)
                assert (await t.outsider.post("exchange/verify", json=method)).status_code in (403, 404)
        modified = dict(imported, envelope_digest="b" * 64)
        assert (await t.reader.post("exchange/verify", json={"envelope": modified})).status_code == 409
        assert (await t.reader.post("exchange/verify", json=dict(saved, payload={}))).status_code == 409
        rows = (await t.reader.get("exchange/records", params=SCOPE)).raise_for_status().json()["records"]
        assert {r["exchange_id"] for r in rows} == {"exchangeA", "exchangeB"}
        assert all("payload" not in r for r in rows)
        assert (await t.outsider.get("exchange/records")).json() == {"records": []}
        assert (await t.outsider.get("exchange/records", params=SCOPE)).status_code == 403
        assert (await t.other_builder.post("exchange/export", json=body)).status_code == 403


@pytest.mark.parametrize("change", ["digest", "body", "index"])
async def test_exchange_storage_corruption_blocks_list_and_verification(exchange, change):
    t = exchange
    body = dict(**EXCHANGE, payload={"field": "original"})
    (await t.builder.post("exchange/import", json=body)).raise_for_status()
    row = await t.s.scalar(select(TallyExchangeRecord))
    if change == "digest":
        row.envelope_digest = "e" * 64
    elif change == "index":
        row.executable_in_tse = True
    else:
        row.body = dict(row.body, payload={"field": "changed"})
    await t.s.commit()
    with offline(t.s):
        assert (await t.reader.get("exchange/records")).status_code == 409
        response = await t.reader.post("exchange/verify", json={"exchange_id": "exchangeA"})
        assert response.status_code == 409 and "changed" not in response.text


async def test_platform_routes_and_query_parameters_use_the_frozen_service_signatures(host, monkeypatch):
    t = host
    scope = dict(**SCOPE, object_id="objectA", purpose="query")
    entry = seal_cutover_entry(**scope, entry_id="entryA", writer_authority="tsm2", release_id="releaseA",
                               enabled_surfaces=["gateway_mcp_a2a"], updated_at=NOW, updated_by="builder").wire()
    decision = seal_cutover_decision(**scope, decision_id="decisionA", surface="gateway_mcp_a2a",
                                     resolved_authority="tsm2", release_id="releaseA", allowed=True,
                                     registry_revision=1, decided_at=NOW).wire()
    rollback = seal_cutover_entry(**dict(entry, writer_authority="legacy", release_id=None, revision=2,
                                        previous_authority="tsm2")).wire()
    cutover = SimpleNamespace(
        list_cutover_routes=AsyncMock(return_value=[entry]), set_cutover_route=AsyncMock(return_value=entry),
        resolve_cutover_route=AsyncMock(return_value=decision), rollback_cutover_route=AsyncMock(return_value=rollback),
    )
    monkeypatch.setattr(api, "_p5_cutover", lambda: cutover)
    reservation = dict(**SCOPE, kind="query", idempotency_key="once", request_digest=digest("request"))
    job = seal_job_receipt(**reservation, job_id="jobA", actor_id="builder", created_at=NOW, updated_at=NOW,
                           state="queued").wire()
    cancelled = seal_job_receipt(**dict(job, state="cancelled", cancel_reason="stop", cancelled_at=NOW)).wire()
    policy = t.rule.wire()
    platform = SimpleNamespace(
        list_tenant_policies=AsyncMock(return_value=[policy]), upsert_tenant_policy=AsyncMock(return_value=policy),
        check_tenant_quota=AsyncMock(return_value={"allowed": True}), reserve_platform_job=AsyncMock(return_value=job),
        cancel_platform_job=AsyncMock(return_value=cancelled), list_platform_audit=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(api, "_p5_platform", lambda: platform)
    actor = await access.resolve_person(t.s, uid="builder")
    for path, method, key, params in (
        (CUTOVER, cutover.list_cutover_routes, "routes", SCOPE),
        (POLICIES, platform.list_tenant_policies, "policies", SCOPE),
        ("platform/audit", platform.list_platform_audit, "events", dict(**SCOPE, limit=7)),
    ):
        response = await t.builder.get(path, params=params)
        assert response.raise_for_status().json() == {key: method.return_value}
        method.assert_awaited_once_with(t.s, actor, **params)
    for path, method, body in (
        (CUTOVER, cutover.set_cutover_route, entry),
        (CUTOVER + "/resolve", cutover.resolve_cutover_route, dict(**scope, surface="gateway_mcp_a2a")),
        (CUTOVER + "/rollback", cutover.rollback_cutover_route, dict(**scope, expected_revision=1)),
        (POLICIES, platform.upsert_tenant_policy, policy),
        ("platform/tenants/quota-check", platform.check_tenant_quota, dict(**SCOPE, source_ids=[])),
        ("platform/jobs/reserve", platform.reserve_platform_job, reservation),
        ("platform/jobs/jobA/cancel", platform.cancel_platform_job, dict(**SCOPE, reason="stop")),
    ):
        response = await t.builder.post(path, json=body)
        assert response.raise_for_status().json() == method.return_value
        if path.endswith("/cancel"):
            method.assert_awaited_once_with(t.s, actor, "jobA", body)
        else:
            method.assert_awaited_once_with(t.s, actor, body)
    assert (await t.builder.get("platform/audit", params=dict(SCOPE, limit=0))).status_code == 422


async def test_reader_cannot_reach_any_mutation_and_retired_actor_cannot_read(host):
    t = host
    for path in (CUTOVER, CUTOVER + "/rollback", POLICIES, "platform/jobs/reserve", "platform/jobs/jobA/cancel",
                 "exchange/export", "exchange/import", SNAPSHOT, RECEIPTS):
        response = await t.reader.post(path, json={})
        assert response.status_code == 403 and response.json()["code"] == "manage_required", path
    (await t.s.get(User, "builder")).disabled = True
    await t.s.commit()
    for path in (CUTOVER, POLICIES, "platform/audit", "exchange/records", RECEIPTS):
        response = await t.builder.get(path, params=SCOPE)
        assert response.status_code == 403 and response.json()["code"] == "identity_changed", path


async def test_policy_revocation_and_policy_tampering_take_effect_on_replay(exchange):
    t = exchange
    data = bundle(snapshot(t.core), snapshot(t.core, 1))
    (await t.builder.post(RECEIPTS, json=data)).raise_for_status()
    (await t.builder.post("exchange/export", json=dict(**EXCHANGE, definition={}))).raise_for_status()
    row = await t.s.scalar(select(TallyTenantPolicy))
    rule = seal_tenant_policy(**SCOPE, revision=2, allowed_actor_ids=["builder"])
    row.body, row.revision, row.policy_digest = rule.wire(), rule.revision, rule.policy_digest
    await t.s.commit()
    assert (await t.reader.post(VERIFY)).status_code == 404
    assert (await t.reader.get(RECEIPTS)).json() == {"receipts": []}
    assert (await t.reader.get("exchange/records")).json() == {"records": []}
    assert (await t.reader.post("exchange/verify", json={"exchange_id": "exchangeA"})).status_code == 404
    row.body = dict(row.body, allowed_actor_ids=["reader"])
    await t.s.commit()
    for method in (RECEIPTS, "exchange/records"):
        response = await t.reader.get(method)
        assert response.status_code == 409 and response.json()["code"] == "tenant_policy_corrupt"


async def test_session_tenant_cannot_be_broadened_even_with_admin_privileges(exchange):
    t = exchange
    data = bundle(snapshot(t.core), snapshot(t.core, 1))
    (await t.builder.post(RECEIPTS, json=data)).raise_for_status()
    request = dict(**EXCHANGE, definition={})
    (await t.builder.post("exchange/export", json=request)).raise_for_status()
    t.s.info["tenant_id"] = "tenantA"
    assert (await t.admin.get(RECEIPTS)).json() == {"receipts": []}
    assert (await t.admin.get("exchange/records")).json() == {"records": []}
    assert (await t.admin.post(VERIFY)).status_code == 404
    assert (await t.admin.post("exchange/verify", json={"exchange_id": "exchangeA"})).status_code == 404
    for item in (POLICIES, "platform/audit", "exchange/records", RECEIPTS):
        assert (await t.admin.get(item, params=SCOPE)).status_code == 403
    for item, body in ((RECEIPTS, data), ("exchange/export", request), (POLICIES, SCOPE),
                       ("platform/jobs/reserve", SCOPE), ("platform/jobs/jobA/cancel", SCOPE),
                       ("platform/tenants/quota-check", SCOPE)):
        response = await t.admin.post(item, json=body)
        assert response.status_code == 403 and response.json()["code"] == "tenant_mismatch"


async def test_no_policy_allows_only_owner_and_admin_to_read_stored_artifacts(exchange):
    t = exchange
    await t.s.delete(await t.s.scalar(select(TallyTenantPolicy)))
    await t.s.commit()
    data = bundle(snapshot(t.core), snapshot(t.core, 1))
    (await t.builder.post(RECEIPTS, json=data)).raise_for_status()
    (await t.builder.post("exchange/export", json=dict(**EXCHANGE, definition={}))).raise_for_status()
    for client in (t.builder, t.admin):
        assert (await client.post(VERIFY)).status_code == 200
        assert len((await client.get("exchange/records")).json()["records"]) == 1
    for client in (t.reader, t.other_builder):
        assert (await client.post(VERIFY)).status_code == 404
        assert (await client.get("exchange/records")).json() == {"records": []}


async def test_exchange_rejects_unsafe_text_and_auto_publication_before_writing(exchange):
    t = exchange
    for data in ({"nested": ["SELECT hidden FROM internal"]}, {"nested": {"authorization": "hidden"}}):
        response = await t.builder.post("exchange/import", json=dict(**EXCHANGE, payload=data))
        assert response.status_code == 422 and response.json()["code"] == "private_label"
        assert "hidden" not in response.text
    response = await t.builder.post("exchange/import", json=dict(**EXCHANGE, payload={}, auto_published=True))
    assert response.status_code == 422 and not await t.s.scalar(select(TallyExchangeRecord))


def test_accepted_verdict_cannot_override_the_correctness_floor_or_mutated_typed_digest(core):
    data = bundle(snapshot(core), snapshot(core, 1))
    receipt = BlindAcceptanceReceipt.model_validate(data["receipt"])
    receipt.receipt_digest += " "
    with pytest.raises(Refusal) as error:
        FrozenCoreBlindRunner().verify_receipt_offline(**dict(data, receipt=receipt))
    assert error.value.status == 409
    data["receipt"]["correctness_floor_violations"] = 1
    data["receipt"].pop("receipt_digest")
    data["receipt"]["receipt_digest"] = digest(["tally.blind_receipt/5.0.0", data["receipt"]])
    with pytest.raises(Refusal) as error:
        FrozenCoreBlindRunner().verify_receipt_offline(**data)
    assert error.value.status == 409
