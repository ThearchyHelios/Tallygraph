"""Phase 5 frozen contract unit tests: acyclic imports, explicit seals, fail-closed guards & protocol doubles."""
from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.tally.v2_contracts import (
    PLATFORM_EDITION_V5,
    AuditMetricEvent,
    BlindAcceptanceReceipt,
    BlindAcceptanceRunner,
    BlindEnterpriseCaseSpec,
    BlindStageReceipt,
    CutoverRegistryEntry,
    CutoverRouteDecision,
    CutoverRouter,
    FrozenCoreFileHash,
    FrozenCoreManifest,
    IdempotentJobReceipt,
    LegacyFallbackRefusal,
    LossDisclosure,
    SemanticExchangeAdapter,
    SemanticExchangeEnvelope,
    TenantPlatformService,
    TenantQuotaDecision,
    TenantQuotaUsage,
    TenantWorkspacePolicy,
    compute_audit_event_digest,
    compute_blind_receipt_digest,
    compute_cutover_decision_digest,
    compute_cutover_entry_digest,
    compute_exchange_digest,
    compute_frozen_core_digest,
    compute_frozen_manifest_digest,
    compute_job_receipt_digest,
    compute_tenant_policy_digest,
    seal_audit_event,
    seal_blind_acceptance_receipt,
    seal_cutover_decision,
    seal_cutover_entry,
    seal_exchange_envelope,
    seal_frozen_manifest,
    seal_job_receipt,
    seal_tenant_policy,
)

NOW = datetime(2026, 12, 30, 8, 0, 0, tzinfo=UTC)
SHA_A = "a" * 64
SHA_B = "b" * 64
COMMIT_HEX = "99dd71e5e6e8ed55fe0c5902eac02cf18d9a794f"


def _baseline_cutover_entry() -> CutoverRegistryEntry:
    return seal_cutover_entry(
        entry_id="cut_01",
        tenant_id="tenant_a",
        space_id="space_01",
        object_id="metric_rev",
        purpose="attribution",
        writer_authority="tsm2",
        release_id="rel_01",
        revision=1,
        enabled_surfaces=["chat_attribution", "harness_diagnostics"],
        forbid_silent_fallback=True,
        rollback_routing_only=True,
        updated_at=NOW,
        updated_by="admin_1",
    )


def _baseline_blind_receipt(
    *,
    accepted: bool = True,
    after_core_digest: str = SHA_A,
    manifest_before: str = SHA_A,
    manifest_after: str = SHA_B,
) -> BlindAcceptanceReceipt:
    return seal_blind_acceptance_receipt(
        receipt_id="blind_01",
        case_id="case_unseen_01",
        tenant_id="tenant_blind",
        space_id="space_blind",
        frozen_core_digest_before=SHA_A,
        frozen_core_digest_after=after_core_digest,
        frozen_manifest_digest_before=manifest_before,
        frozen_manifest_digest_after=manifest_after,
        generality_zero_core_edits=(SHA_A == after_core_digest),
        database_dialects_verified=["sqlite", "postgresql", "mysql"],
        stages=[
            BlindStageReceipt(
                stage="learn",
                passed=True,
                offline_verify_passed=True,
                zero_business_db_opens_on_verify=True,
                masking_clean=True,
                record_ids=["rec_learn_1"],
                detail="学习与试算通过",
            ),
            BlindStageReceipt(
                stage="investigate_redirect",
                passed=True,
                offline_verify_passed=True,
                zero_business_db_opens_on_verify=True,
                masking_clean=True,
                record_ids=["rec_inv_1"],
                detail="反驳后自主改向通过",
            ),
        ],
        refusal_controls_verified=["missing_obligation_unobserved", "unmapped_filter_refused"],
        correctness_floor_violations=0,
        historical_tags_replayed=[
            "tsm2-phase1-accepted",
            "tsm2-phase2-accepted",
            "tsm2-phase3-accepted",
            "tsm2-phase4-accepted",
        ],
        accepted=accepted,
        executed_at=NOW,
    )


def test_cold_imports_strictly_acyclic():
    modules = [
        "app.tally.v2_contracts.tsm_ir",
        "app.tally.v2_contracts.proofs",
        "app.tally.v2_contracts.llm_protocol",
        "app.tally.v2_contracts.tse_plan",
        "app.tally.v2_contracts.host_storage",
        "app.tally.v2_contracts.phase2_temporal",
        "app.tally.v2_contracts.phase3_planning",
        "app.tally.v2_contracts.phase4_investigation",
        "app.tally.v2_contracts.phase5_platform",
        "app.tally.v2_contracts",
    ]
    repo = Path(__file__).resolve().parents[2]
    for mod in modules:
        code = (
            f"import importlib, sys; importlib.import_module({mod!r}); "
            "bad = [m for m in sys.modules if m.startswith(('app.tally.tse.', 'app.tally.tae.', 'app.tally.host.', 'app.db.', 'app.api.'))]; "
            "assert not bad, bad"
        )
        res = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{mod} cold import failed: {res.stderr}"

    import ast

    tree = ast.parse((repo / "backend/app/tally/v2_contracts/phase5_platform.py").read_text("utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not any(
                tok in node.module for tok in ("tsm", "tse", "tae", "host", "db", "api")
            ), f"Forbidden import in phase5_platform.py: {node.module}"


def test_cutover_entry_and_decision_seals_and_fail_closed_guards():
    entry = _baseline_cutover_entry()
    assert entry.edition == PLATFORM_EDITION_V5
    assert entry.entry_digest == compute_cutover_entry_digest(entry)

    # Altered digest fails closed.
    bad = entry.wire()
    bad["entry_digest"] = SHA_B
    with pytest.raises(ValidationError):
        CutoverRegistryEntry.model_validate(bad)

    # TSM 2.0 cutover requires release_id and forbids silent fallback.
    with pytest.raises(ValidationError):
        seal_cutover_entry(**{**entry.wire(), "release_id": None})
    with pytest.raises(ValidationError):
        seal_cutover_entry(**{**entry.wire(), "forbid_silent_fallback": False})
    with pytest.raises(ValidationError):
        seal_cutover_entry(**{**entry.wire(), "rollback_routing_only": False})
    # Revision > 1 requires previous_authority; revision 1 forbids it.
    with pytest.raises(ValidationError):
        seal_cutover_entry(**{**entry.wire(), "revision": 2, "previous_authority": None})
    with pytest.raises(ValidationError):
        seal_cutover_entry(**{**entry.wire(), "revision": 1, "previous_authority": "legacy"})

    # Rollback to legacy keeps rollback_routing_only=True and records previous_authority.
    rollback = seal_cutover_entry(
        **{
            **entry.wire(),
            "writer_authority": "legacy",
            "release_id": None,
            "revision": 2,
            "previous_authority": "tsm2",
        }
    )
    assert rollback.writer_authority == "legacy" and rollback.rollback_routing_only

    # Cutover route decision: allowed vs explicit refusal.
    ok_dec = seal_cutover_decision(
        decision_id="dec_01",
        surface="chat_attribution",
        tenant_id="tenant_a",
        space_id="space_01",
        object_id="metric_rev",
        purpose="attribution",
        resolved_authority="tsm2",
        release_id="rel_01",
        registry_revision=1,
        allowed=True,
        decided_at=NOW,
    )
    assert ok_dec.decision_digest == compute_cutover_decision_digest(ok_dec)

    refusal = LegacyFallbackRefusal(
        code="unmapped_filter_dropped",
        surface="harness_diagnostics",
        space_id="space_01",
        object_id="metric_rev",
        purpose="attribution",
        reason="存在未映射显式筛选条件，拒绝静默丢弃并放宽查询范围。",
        unmapped_filters=["region_tier"],
    )
    denied = seal_cutover_decision(
        decision_id="dec_02",
        surface="harness_diagnostics",
        tenant_id="tenant_a",
        space_id="space_01",
        object_id="metric_rev",
        purpose="attribution",
        resolved_authority="tsm2",
        release_id="rel_01",
        registry_revision=1,
        allowed=False,
        refusal=refusal,
        decided_at=NOW,
    )
    assert not denied.allowed and denied.fallback_blocked

    # unmapped_filter_dropped without filter names fails.
    with pytest.raises(ValidationError):
        LegacyFallbackRefusal(
            code="unmapped_filter_dropped",
            surface="harness_diagnostics",
            space_id="space_01",
            object_id="metric_rev",
            purpose="attribution",
            reason="缺少筛选键",
            unmapped_filters=[],
        )
    # Refusal scope mismatch fails.
    with pytest.raises(ValidationError):
        seal_cutover_decision(
            decision_id="dec_03",
            surface="chat_attribution",
            tenant_id="tenant_a",
            space_id="space_01",
            object_id="metric_rev",
            purpose="attribution",
            resolved_authority="tsm2",
            release_id="rel_01",
            registry_revision=1,
            allowed=False,
            refusal=refusal,
            decided_at=NOW,
        )


def test_tenant_policy_quota_job_and_audit_seals():
    policy = seal_tenant_policy(
        tenant_id="tenant_a",
        space_id="space_01",
        allowed_source_ids=["src_1"],
        allowed_actor_ids=["actor_1"],
        max_concurrent_jobs=2,
        max_daily_queries=50,
        max_rows_per_query=10000,
        max_model_calls_per_day=20,
    )
    assert policy.policy_digest == compute_tenant_policy_digest(policy)
    with pytest.raises(ValidationError):
        seal_tenant_policy(**{**policy.wire(), "allow_cross_tenant_read": True})
    with pytest.raises(ValidationError):
        seal_tenant_policy(**{**policy.wire(), "allow_cross_tenant_template_share": True})

    usage = TenantQuotaUsage(
        tenant_id="tenant_a",
        space_id="space_01",
        day_utc="2026-12-30",
        active_jobs=2,
        daily_queries_used=10,
        daily_model_calls_used=2,
        requested_rows=500,
    )
    q_dec = TenantQuotaDecision(
        tenant_id="tenant_a",
        space_id="space_01",
        allowed=False,
        violated_limits=["max_concurrent_jobs"],
        policy_digest=policy.policy_digest,
        usage=usage,
    )
    assert not q_dec.allowed
    with pytest.raises(ValidationError):
        TenantQuotaDecision(
            tenant_id="tenant_a",
            space_id="space_01",
            allowed=True,
            violated_limits=["max_concurrent_jobs"],
            policy_digest=policy.policy_digest,
            usage=usage,
        )

    job_ok = seal_job_receipt(
        job_id="job_01",
        tenant_id="tenant_a",
        space_id="space_01",
        actor_id="actor_1",
        kind="investigation",
        idempotency_key="idem_01",
        request_digest=SHA_A,
        state="succeeded",
        queries_charged=2,
        rows_charged=42,
        model_calls_charged=3,
        result_record_id="rec_01",
        created_at=NOW,
        updated_at=NOW + timedelta(seconds=5),
    )
    assert job_ok.receipt_digest == compute_job_receipt_digest(job_ok)

    # Succeeded job requires result_record_id; cancelled job requires cancelled_at + cancel_reason.
    with pytest.raises(ValidationError):
        seal_job_receipt(**{**job_ok.wire(), "result_record_id": None})
    # Storage-aligned length bounds prevent PostgreSQL/MySQL truncation failures.
    with pytest.raises(ValidationError):
        seal_job_receipt(**{**job_ok.wire(), "idempotency_key": "k" * 129})
    with pytest.raises(ValidationError):
        seal_job_receipt(**{**job_ok.wire(), "result_record_id": "r" * 65})
    with pytest.raises(ValidationError):
        seal_job_receipt(**{**job_ok.wire(), "actor_id": "a" * 129})
    job_cancel = seal_job_receipt(
        job_id="job_02",
        tenant_id="tenant_a",
        space_id="space_01",
        actor_id="actor_1",
        kind="learning",
        idempotency_key="idem_02",
        request_digest=SHA_B,
        state="cancelled",
        created_at=NOW,
        updated_at=NOW + timedelta(seconds=3),
        cancelled_at=NOW + timedelta(seconds=2),
        cancel_reason="用户主动取消长任务",
    )
    assert job_cancel.state == "cancelled"
    with pytest.raises(ValidationError):
        seal_job_receipt(**{**job_cancel.wire(), "cancel_reason": None})

    audit = seal_audit_event(
        event_id="evt_01",
        tenant_id="tenant_a",
        space_id="space_01",
        actor_id="actor_1",
        surface="gateway_mcp_a2a",
        category="quota",
        action="check_quota",
        outcome="refused",
        latency_ms=4,
        refusal_code="max_concurrent_jobs",
        metadata={"active_jobs": 2, "limit": 2},
        recorded_at=NOW,
    )
    assert audit.event_digest == compute_audit_event_digest(audit)
    with pytest.raises(ValidationError):
        seal_audit_event(**{**audit.wire(), "refusal_code": None})


def test_semantic_exchange_equivalence_and_loss_disclosure_invariants():
    env_full = seal_exchange_envelope(
        exchange_id="ex_01",
        format="dbt_metricflow_v1",
        format_version="0.214.0",
        direction="export",
        tenant_id="tenant_a",
        space_id="space_01",
        source_definition_digest=SHA_A,
        equivalence="full_equivalent",
        executable_in_tse=True,
        payload={"semantic_models": [], "metrics": []},
        losses=[],
    )
    assert env_full.envelope_digest == compute_exchange_digest(env_full)

    # Whitespace-distinct payload keys MUST be preserved verbatim without silent collision.
    ws_env = seal_exchange_envelope(
        exchange_id="ex_ws",
        format="dbt_metricflow_v1",
        format_version="0.214.0",
        direction="export",
        tenant_id="tenant_a",
        space_id="space_01",
        source_definition_digest=SHA_A,
        equivalence="full_equivalent",
        executable_in_tse=True,
        payload={"metrics": 7, " metrics ": 41, "nested": {" k ": " v "}},
        losses=[],
    )
    assert ws_env.payload == {"metrics": 7, " metrics ": 41, "nested": {" k ": " v "}}
    reloaded = SemanticExchangeEnvelope.model_validate(ws_env.wire())
    assert reloaded.payload == {"metrics": 7, " metrics ": 41, "nested": {" k ": " v "}}

    # Raw payload validation MUST reject NaN, inf, -inf, and nested non-string dict keys before serialization.
    for bad_payload in (
        {"limit": float("nan")},
        {"limit": float("inf")},
        {"limit": -float("inf")},
        {"metrics": {1: 7, "1": 41}},
    ):
        with pytest.raises(ValidationError):
            seal_exchange_envelope(
                exchange_id="ex_bad",
                format="dbt_metricflow_v1",
                format_version="0.214.0",
                direction="export",
                tenant_id="tenant_a",
                space_id="space_01",
                source_definition_digest=SHA_A,
                equivalence="full_equivalent",
                executable_in_tse=True,
                payload=bad_payload,
                losses=[],
            )

    scoped_loss = LossDisclosure(
        element_path="facts.sales.effective_window",
        feature="bitemporal_cutoff",
        severity="scoped",
        reason="外部清单仅在已生效视图范围内等价，双时态知识截止仍由 TSE 保留。",
        affected_operations=["C10"],
    )
    env_scoped = seal_exchange_envelope(
        exchange_id="ex_02",
        format="wren_mdl_v1",
        format_version="0.9.0",
        direction="import",
        tenant_id="tenant_a",
        space_id="space_01",
        source_definition_digest=SHA_B,
        equivalence="scoped_equivalent",
        executable_in_tse=True,
        payload={"catalog": "c", "schema": "s", "models": []},
        losses=[scoped_loss],
    )
    assert not env_scoped.auto_published

    blocking_loss = LossDisclosure(
        element_path="formula.median_price",
        feature="unsupported_median_approx",
        severity="blocking",
        reason="外部中位数聚合禁止近似为平均值，仅可保留原文往返。",
        affected_operations=["C01", "C04", "C05"],
    )
    env_rt = seal_exchange_envelope(
        exchange_id="ex_03",
        format="dbt_metricflow_v1",
        format_version="0.214.0",
        direction="import",
        tenant_id="tenant_a",
        space_id="space_01",
        source_definition_digest=SHA_A,
        equivalence="roundtrip_only",
        executable_in_tse=False,
        payload={"metrics": [{"name": "median_price"}]},
        losses=[blocking_loss],
    )
    assert not env_rt.executable_in_tse

    # Blocking loss cannot be marked executable_in_tse=True or full_equivalent; auto_published forbidden.
    with pytest.raises(ValidationError):
        seal_exchange_envelope(**{**env_rt.wire(), "executable_in_tse": True})
    with pytest.raises(ValidationError):
        seal_exchange_envelope(**{**env_full.wire(), "losses": [scoped_loss]})
    with pytest.raises(ValidationError):
        seal_exchange_envelope(**{**env_scoped.wire(), "auto_published": True})
    with pytest.raises(ValidationError):
        seal_exchange_envelope(**{**env_full.wire(), "no_silent_numeric_drift": False})


def test_frozen_core_manifest_and_blind_acceptance_receipt():
    manifest_t0 = seal_frozen_manifest(
        git_commit=COMMIT_HEX,
        captured_at=NOW,
        core_roots=["backend/app/tally"],
        files=[
            FrozenCoreFileHash(relative_path="backend/app/tally/contracts.py", sha256=SHA_A, byte_size=1234),
            FrozenCoreFileHash(relative_path="backend/app/tally/editions.py", sha256=SHA_B, byte_size=2345),
        ],
    )
    manifest_t1 = seal_frozen_manifest(
        git_commit=COMMIT_HEX,
        captured_at=NOW + timedelta(seconds=1),
        core_roots=["backend/app/tally"],
        files=manifest_t0.files,
    )
    assert manifest_t0.core_digest == compute_frozen_core_digest(manifest_t0)
    assert manifest_t0.manifest_digest == compute_frozen_manifest_digest(manifest_t0)
    # Identical core captured 1s later has identical core_digest but distinct timestamped manifest_digest!
    assert manifest_t0.core_digest == manifest_t1.core_digest
    assert manifest_t0.manifest_digest != manifest_t1.manifest_digest

    # Unsorted files, dot/empty segments (core/./x, core//x), or path outside core_roots fail closed.
    with pytest.raises(ValidationError):
        seal_frozen_manifest(
            git_commit=COMMIT_HEX,
            captured_at=NOW,
            core_roots=["backend/app/tally"],
            files=list(reversed(manifest_t0.files)),
        )
    for bad_path in (
        "backend/app/tally/./contracts.py",
        "backend/app/tally//contracts.py",
        "backend/app/tally/",
        "backend/app/tally/ /contracts.py",
        "backend/app/tally/\x00/contracts.py",
    ):
        with pytest.raises(ValidationError):
            FrozenCoreFileHash(relative_path=bad_path, sha256=SHA_A, byte_size=10)
    with pytest.raises(ValidationError):
        seal_frozen_manifest(
            git_commit=COMMIT_HEX,
            captured_at=NOW,
            core_roots=["backend/app/tally"],
            files=[FrozenCoreFileHash(relative_path="backend/app/api/tally.py", sha256=SHA_A, byte_size=10)],
        )

    spec = BlindEnterpriseCaseSpec(
        case_id="case_unseen_01",
        tenant_id="tenant_blind",
        space_id="space_blind",
        unseen_domain_tag="synthetic_logistics_v1",
        database_dialects=["sqlite", "postgresql", "mysql"],
        required_stages=["learn", "investigate_redirect"],
        expected_refusal_controls=["missing_obligation_unobserved"],
        frozen_core_digest=manifest_t0.core_digest,
    )
    assert spec.frozen_core_digest == manifest_t1.core_digest

    receipt = _baseline_blind_receipt(
        manifest_before=manifest_t0.manifest_digest,
        manifest_after=manifest_t1.manifest_digest,
    )
    assert receipt.receipt_digest == compute_blind_receipt_digest(receipt)
    assert receipt.accepted and receipt.generality_zero_core_edits
    # Round-trip JSON revalidation MUST pass.
    assert BlindAcceptanceReceipt.model_validate(receipt.wire()) == receipt

    # Typed stage constructed with blank record_ids=[""] MUST be rejected by revalidate_instances.
    forged_stage = BlindStageReceipt.model_construct(
        stage="learn",
        passed=True,
        offline_verify_passed=True,
        zero_business_db_opens_on_verify=True,
        masking_clean=True,
        record_ids=[""],
        detail="invalid stage",
    )
    with pytest.raises(ValidationError):
        seal_blind_acceptance_receipt(**{**receipt.wire(), "stages": [forged_stage, receipt.stages[1]]})

    # Core drift forbids accepted=True.
    with pytest.raises(ValidationError):
        _baseline_blind_receipt(accepted=True, after_core_digest=SHA_B)
    rejected_drift = _baseline_blind_receipt(accepted=False, after_core_digest=SHA_B)
    assert not rejected_drift.accepted and not rejected_drift.generality_zero_core_edits

    # Correctness violation or failed offline verify forbids accepted=True.
    with pytest.raises(ValidationError):
        seal_blind_acceptance_receipt(**{**receipt.wire(), "correctness_floor_violations": 1})
    bad_stage = receipt.stages[0].wire()
    bad_stage["zero_business_db_opens_on_verify"] = False
    with pytest.raises(ValidationError):
        seal_blind_acceptance_receipt(**{**receipt.wire(), "stages": [bad_stage, receipt.stages[1].wire()]})

    # Altered receipt digest fails closed.
    tampered = receipt.wire()
    tampered["receipt_digest"] = SHA_B
    with pytest.raises(ValidationError):
        BlindAcceptanceReceipt.model_validate(tampered)


def test_runtime_protocols_and_orm_metadata():
    from app.db.models_tally import (
        TallyAuditEvent,
        TallyBlindReceipt,
        TallyCutoverRoute,
        TallyExchangeRecord,
        TallyPlatformJob,
        TallyTenantPolicy,
    )

    class _CutoverDouble:
        async def get_entry(self, tenant_id, space_id, object_id, purpose): ...
        async def set_entry(self, entry): ...
        async def resolve_route(self, *, surface, tenant_id, space_id, object_id, purpose, authorized=True, unmapped_filters=None): ...

    class _PlatformDouble:
        async def upsert_policy(self, policy): ...
        async def check_quota(self, *, tenant_id, space_id, actor_id, source_ids, requested_rows=0, requested_model_calls=0): ...
        async def reserve_job(self, *, tenant_id, space_id, actor_id, kind, idempotency_key, request_digest): ...
        async def cancel_job(self, *, tenant_id, space_id, job_id, reason): ...
        async def record_audit(self, event): ...

    class _ExchangeDouble:
        format = "dbt_metricflow_v1"
        format_version = "0.214.0"
        def export_definition(self, definition, *, exchange_id, tenant_id, space_id): ...
        def import_definition(self, payload, *, exchange_id, tenant_id, space_id): ...
        def verify_exchange_offline(self, envelope): ...

    class _BlindDouble:
        def snapshot_frozen_core(self, repo_root, *, git_commit, core_roots): ...
        def verify_receipt_offline(self, receipt, *, spec, manifest_before, manifest_after): ...

    assert isinstance(_CutoverDouble(), CutoverRouter)
    assert isinstance(_PlatformDouble(), TenantPlatformService)
    assert isinstance(_ExchangeDouble(), SemanticExchangeAdapter)
    assert isinstance(_BlindDouble(), BlindAcceptanceRunner)
    assert {
        TallyCutoverRoute.__tablename__,
        TallyTenantPolicy.__tablename__,
        TallyPlatformJob.__tablename__,
        TallyAuditEvent.__tablename__,
        TallyExchangeRecord.__tablename__,
        TallyBlindReceipt.__tablename__,
    } == {
        "tally_cutover_routes",
        "tally_tenant_policies",
        "tally_platform_jobs",
        "tally_audit_events",
        "tally_exchange_records",
        "tally_blind_receipts",
    }
    from sqlalchemy.dialects import mysql, postgresql, sqlite
    from sqlalchemy.schema import CreateTable

    tables = (
        TallyCutoverRoute.__table__,
        TallyTenantPolicy.__table__,
        TallyPlatformJob.__table__,
        TallyAuditEvent.__table__,
        TallyExchangeRecord.__table__,
        TallyBlindReceipt.__table__,
    )
    for dialect in (sqlite.dialect(), postgresql.dialect(), mysql.dialect()):
        for tbl in tables:
            ddl = str(CreateTable(tbl).compile(dialect=dialect))
            assert tbl.name in ddl
            if dialect.name == "mysql":
                assert "utf8mb4_bin" in ddl
