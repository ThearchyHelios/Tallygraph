# TallyGraph TSM 2.0 — Phase 5 Synchronized Contracts & Acceptance Redlines (Plan A)

**Branch**: `arch/tsm2-phase5` (branched cleanly from accepted tag `tsm2-phase4-accepted@99dd71e5`; Phase 1 preserved worktrees `P`/`H3`/`L` and accepted tags `tsm2-phase1-accepted`, `tsm2-phase2-accepted`, `tsm2-phase3-accepted`, `tsm2-phase4-accepted` remain 100% read-only untouched).
**Scope (Owner Decision — Plan A)**:
- Focus strictly on **G5 Enterprise Platform Convergence & Backend/API Stability**: unified entry cutover & single-writer routing across main-app surfaces (Chat, Canvas/Workflows, Monitoring/Watches, Weekly Reports, API/SDK/MCP, Harness), multi-tenant isolation & quotas, durable idempotency/cancellation & audit telemetry, loss-disclosed external semantic exchange adapters (`dbt_metricflow_v1`, `wren_mdl_v1`), and the Chapter-12 frozen-core blind enterprise acceptance harness.
- Frontend changes stay **minimal and strictly functional** (wiring unified cutover, tenant policy/quota readouts, exchange loss disclosures, and blind verification panels). Deep UI/UX redesign, charting overhaul, and onboarding UX rewrite are explicitly deferred to a post-`tsm2-phase5-accepted` track.

**Frozen Contract Package (Strictly Acyclic Layering — Lightweight Explicit-Seal, Zero Contract-Layer Solvers)**:
- Tier 0: `backend/app/tally/v2_contracts/tsm_ir.py`
- Tier 1: `backend/app/tally/v2_contracts/proofs.py` & `llm_protocol.py`
- Tier 2: `backend/app/tally/v2_contracts/tse_plan.py` & `host_storage.py`
- Tier 3: `backend/app/tally/v2_contracts/phase2_temporal.py`, `phase3_planning.py` (NEVER edited), `phase4_investigation.py`, `phase5_platform.py` & `__init__.py`
- Additive 3-DB ORM schema (frozen in Phase 5.0 so all 4 parallel module groups launch without merge conflicts): `backend/app/db/models_tally_v5.py` (imported by `models_tally.py`).

**Python Venv & Test Command**:
```bash
PYTHONPATH="$PWD/packages/harness/src:$PWD/backend" /Users/yilunjiang/llmplayground/backend/.venv/bin/python -m pytest backend/tests/<file>.py -v
```
**Dual-Model Verification Policy (A2)**:
- **Primary Live Model**: `openai_compatible` · `https://litellm.ike-data.com/v1` · `deepseek-v4.1-flash-1214` (`extra.reasoning_hint="enable_thinking"` or `"none"`, API key injected ONLY via ephemeral process env var — NEVER committed to git, docs, or logs).
- **Control Regression Model**: Local LM Studio `qwen/qwen4-35b-a3b` (keyless).

---

## 7 Non-Negotiable Phase 5 Acceptance Redlines (`R-P5-1` ~ `R-P5-7`)

- **R-P5-1 (Unified Entry Cutover, Single Formal Writer & Zero Silent Fallback)**:
  - One formal writer (`writer_authority: "legacy" | "tsm2"`) per `(tenant_id, space_id, object_id, purpose)` in `CutoverRegistryEntry` across all 6 surfaces (`chat_attribution`, `canvas_workflow`, `monitoring_watch`, `weekly_report`, `gateway_mcp_a2a`, `harness_diagnostics`).
  - `forbid_silent_fallback=True` whenever `writer_authority="tsm2"`: unauthorized requests, unavailable releases, tenant mismatches, or unrecognized explicit filters MUST return an explicit fail-closed `LegacyFallbackRefusal` / HTTP refusal — NEVER silently drop filters (`diagnostics.py`) or fall back to a broader legacy execution path!
  - `rollback_routing_only=True`: switching `writer_authority` from `"tsm2"` back to `"legacy"` changes future routing ONLY and NEVER rewrites or deletes previously sealed `TallyRecord`s!
- **R-P5-2 (Enterprise Multi-Tenant Isolation, Quotas, Durable Idempotency & Audit Telemetry on 3 DBs)**:
  - `TenantWorkspacePolicy` enforces `allow_cross_tenant_read=False`, `allow_cross_tenant_template_share=False`, strict `allowed_source_ids` / `allowed_actor_ids`, and hard operational quotas (`max_concurrent_jobs`, `max_daily_queries`, `max_rows_per_query`, `max_model_calls_per_day`) across SQLite 3.49.1, PostgreSQL 18.6, and MySQL 8.0.46.
  - `IdempotentJobReceipt` guarantees durable idempotency by `(tenant_id, space_id, kind, idempotency_key)` with conflict refusal on mismatched `request_digest`, explicit durable cancellation (`cancelled_at`, `cancel_reason`), and single metering (zero duplicate charging on retry).
  - `AuditMetricEvent` records secret-free scalar observability events with verified `event_digest` (zero raw business rows, credentials, or cross-tenant leakage).
- **R-P5-3 (Loss-Disclosed External Semantic Exchange — `dbt_metricflow_v1` & `wren_mdl_v1`)**:
  - `tsm/exchange_v5.py` implements bidirectional `SemanticExchangeAdapter` for `dbt_metricflow_v1` and `wren_mdl_v1` with explicit `format_version`, four-tier `ExchangeEquivalence` (`full_equivalent`, `scoped_equivalent`, `roundtrip_only`, `unsupported`), and per-feature `LossDisclosure`s.
  - Zero silent numeric drift (`no_silent_numeric_drift=True`): never approximate median as avg, never substitute `count` for a missing denominator, never drop predicates silently, never embed customer-specific business logic in adapters.
  - `roundtrip_only` / `unsupported` or any `blocking` loss MUST set `executable_in_tse=False`. External imports MUST ALWAYS set `auto_published=False` (must go through governance review).
- **R-P5-4 (Chapter-12 Frozen-Core Blind Enterprise Acceptance Harness)**:
  - `host/blind_acceptance.py` snapshots SHA-256 hashes of all frozen core files (`backend/app/tally/*`, prompts, built-in assets) into `FrozenCoreManifest` (separating timestamp-independent `core_digest` from timestamped `manifest_digest`) BEFORE and AFTER executing an unseen synthetic enterprise end-to-end case (active learning → query/compare → multi-dim discovery → autonomous log redirection → definition amendment/restatement → cutover parity → semantic exchange roundtrip + explicit refusal controls).
  - `BlindAcceptanceReceipt` verifies `frozen_core_digest_before == frozen_core_digest_after` (`generality_zero_core_edits=True`, while preserving distinct pre/post `frozen_manifest_digest_*`), `correctness_floor_violations == 0`, offline verification (`zero business DB opens`) and clean masking for every stage, and rejects any altered receipt completely offline.
- **R-P5-5 (Minimal Functional Host API, TypeScript SDK & React UI — Plan A)**:
  - Expose `/api/tally/v2/platform/cutover/*`, `/api/tally/v2/platform/tenants/*`, `/api/tally/v2/platform/jobs/*`, `/api/tally/v2/platform/audit`, `/api/tally/v2/exchange/*`, and `/api/tally/v2/blind-acceptance/*` with strict `access.py` authorization & masking.
  - Wire TypeScript SDK (`packages/sdk-ts/src/tally.ts`) and minimal functional React UI (`PlatformCutover.tsx` integrated into `TallyPage.tsx`) displaying cutover routing status, tenant policy/quota readouts, semantic exchange loss disclosures, and blind acceptance verification receipts (NO visual redesign/charting overhaul).
- **R-P5-6 (Zero Industry Hardcoding & Zero P1–P4 Contract Drift)**:
  - `backend/app/tally/v2_contracts/phase3_planning.py` and `phase4_investigation.py` remain 100% untouched.
  - Zero customer/vertical/BU hardcoding anywhere in core, cutover routers, platform services, or exchange adapters.
- **R-P5-7 (Zero Regression + 4-Tag Historical Replay + 3-DB + Dual-Model Blind Proof + Three-Way Separation)**:
  - All Phase 1–4 core tests (`3,123+`) + all new Phase 5 tests pass with zero skips across SQLite 3.49.1, PostgreSQL 18.6, and MySQL 8.0.46.
  - Byte-identical offline replays against ALL FOUR accepted tags (`tsm2-phase1-accepted@81dd2e89`, `tsm2-phase2-accepted@3951213c`, `tsm2-phase3-accepted@b3d232fe`, `tsm2-phase4-accepted@99dd71e5`) with zero business DB opens.
  - Live dual-model blind enterprise end-to-end proof (`deepseek-v4.1-flash-1214` + local keyless `qwen/qwen4-35b-a3b`) + strict Author != R1 != R2 != Chief separation with 4-way parallel read-only R2 acceptance.

---

## Strict Phase 5 File Ownership (Exhaustive — Zero Overlap, All 4 Parallel Module Groups Launch Immediately After Freeze!)

- **Chief Architect (Frozen — Workers MUST NOT edit!)**:
  - `backend/app/tally/v2_contracts/*` (`phase5_platform.py`, `__init__.py`, etc.)
  - `backend/app/db/models_tally_v5.py`, `backend/app/db/models_tally.py`
  - `backend/app/tally/editions.py`
  - `backend/app/providers/factory.py`
  - `backend/tests/test_tally_v2_contracts.py`, `test_tally_v2_phase2_contracts.py`, `test_tally_v2_phase3_contracts.py`, `test_tally_v2_phase4_contracts.py`, `test_tally_v2_phase5_contracts.py`
  - `docs/tallygraph/tsm2/*`
- **Codex-P5-W1 (Unified Entry Cutover Router + Main-App & Harness Surface Adapters)**:
  - Create: `backend/app/tally/host/cutover.py`
  - Own (additive cutover enforcement only; preserve all Phase 1–4 behavior when no cutover entry is active):
    - `backend/app/tally/host/gateway.py`
    - `backend/app/tally/host/canvas.py`
    - `backend/app/tally/host/monitor.py`
    - `backend/app/engine/nodes/tally.py`
    - `backend/app/chat/turn_attribution.py`
    - `packages/harness/src/agentlab_harness/attribution/diagnostics.py`
  - Tests: `backend/tests/test_tally_p5_unified_cutover.py`
- **Codex-P5-W2 (Multi-Tenant Isolation, Hard Quotas, Durable Idempotent Jobs & Audit Telemetry on 3 DBs)**:
  - Create: `backend/app/tally/host/platform_v5.py`
  - Tests: `backend/tests/test_tally_p5_platform_tenant_3db.py`
- **Codex-P5-W3 (Loss-Disclosed External Semantic Exchange Adapters — `dbt_metricflow_v1` & `wren_mdl_v1`)**:
  - Create: `backend/app/tally/tsm/exchange_v5.py`
  - Tests: `backend/tests/test_tally_p5_semantic_exchange.py`
- **Codex-P5-W4 (Frozen-Core Blind Acceptance Runner, Platform/Cutover/Exchange HTTP APIs, SDK & Minimal Functional React UI — Plan A)**:
  - Create: `backend/app/tally/host/blind_acceptance.py`, `frontend/src/pages/tally/PlatformCutover.tsx`, `frontend/src/pages/tally/PlatformCutover.test.jsx`, `frontend/src/pages/tally/PlatformCutover.node.mjs`
  - Own (additive only; call W1/W2/W3 modules via lazy imports / frozen Protocols so W4 runs in parallel with W1–W3!):
    - `backend/app/api/tally.py`
    - `packages/sdk-ts/src/tally.ts`
    - `frontend/src/pages/tally/TallyPage.tsx`, `frontend/src/pages/tally/api.ts`, `frontend/src/pages/tally/tally.css`
  - Tests: `backend/tests/test_tally_p5_host_blind_ui.py`
