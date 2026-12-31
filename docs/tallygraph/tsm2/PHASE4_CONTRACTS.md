# TallyGraph TSM 2.0 — Phase 4 Synchronized Contracts & Acceptance Redlines

**Branch**: `arch/tsm2-phase4` (branched cleanly from accepted tag `tsm2-phase3-accepted@b3d232fe`; Phase 1 preserved worktrees `P`/`H3`/`L` and accepted tags `tsm2-phase1-accepted`, `tsm2-phase2-accepted`, `tsm2-phase3-accepted` remain 100% read-only untouched).
**Frozen Contract Package (Strictly Acyclic Layering)**:
- Tier 0: `backend/app/tally/v2_contracts/tsm_ir.py`
- Tier 1: `backend/app/tally/v2_contracts/proofs.py` & `llm_protocol.py`
- Tier 2: `backend/app/tally/v2_contracts/tse_plan.py` & `host_storage.py`
- Tier 3: `backend/app/tally/v2_contracts/phase2_temporal.py`, `phase3_planning.py`, `phase4_investigation.py` & `__init__.py`

**Python Venv & Test Command**:
```bash
PYTHONPATH="$PWD/packages/harness/src:$PWD/backend" /Users/yilunjiang/llmplayground/backend/.venv/bin/python -m pytest backend/tests/<file>.py -v
```
**Dual-Model Verification Policy (A2)**:
- **Primary Live Model**: `openai_compatible` · `https://litellm.ike-data.com/v1` · `deepseek-v4.1-flash-1214` (`extra.reasoning_hint="enable_thinking"` or `"none"`, API key injected ONLY via ephemeral process env var — NEVER committed to git, docs, or logs).
- **Control Regression Model**: Local LM Studio `qwen/qwen4-35b-a3b` (keyless).

---

## 7 Non-Negotiable Phase 4 Acceptance Redlines (`R-P4-1` ~ `R-P4-7`)

- **R-P4-1 (Competing Hypotheses, Falsifiable Predictions & Non-Cancelling Evidence Directions)**:
  - Model competing explanations (`HypothesisInstance`) with falsifiable predictions (`EvidencePrediction`), explicit `EvidenceDirection` (`unobserved | supported | refuted | conflicted`), and `EvidenceRef` binding to certified facts, logs, or documents.
  - Support and refutation NEVER cancel each other out (simultaneous support + refutation MUST mark `conflicted`). Same-origin copies (`source_origin_id`) NEVER inflate `distinct_independent_origins`.
  - Zero hardcoded industry hypothesis catalogs or default prior-incident assumptions.
- **R-P4-2 (Controlled Read-Only Log/Event Connector & Four-Condition Closed-Coverage Refutation Gate on 3 DBs)**:
  - `tse/log_connector.py` executes bounded read-only log/event probes across SQLite 3.49.1, PostgreSQL 18.6, and MySQL 8.0.46, resolving event revision/cancellation chains BEFORE subject/status/time filtering (parity with `tse/evidence.py`), enforcing `row_budget` and `known_at` cutoffs, and emitting sealed `LogCoverageProof` + `LogProbeResult`.
  - **Four-Condition Absent-Log Refutation Gate**: An absent log record (`support_events == 0`) may act as negative refutation (`direction="refuted"`) **ONLY** when ALL FOUR conditions hold without truncation: (1) `obligation_proven`, (2) `visibility_proven`, (3) `closed_watermark_proven` (`watermark_utc >= window_end + late_minutes` and `known_at >= window_end + late_minutes`), and (4) `detection_capability_proven`. If ANY condition fails or the read is truncated, absent records MUST remain strictly `unobserved` with explicit `gaps`, NEVER `refuted`.
- **R-P4-3 (Dynamic Multi-Round Investigation Engine, Evidence-Driven Redirection & Causal Boundary — `tae.investigation/4.0.0`)**:
  - `tae/investigation_v4.py` selects discriminating next actions (`discriminating_pairs / estimated_cost`, prioritizing prerequisite/defect checks and lower-cost closed-coverage probes), updates hypotheses round-by-round under hard `InvestigationBudget` caps (`max_rounds`, `max_model_calls`, `max_queries`, `max_rows`, `max_wall_ms`, `max_hypotheses`), and emits auditable `InvestigationRedirect` records when evidence refutes or conflicts with an active hypothesis and pivots to a competing hypothesis.
  - **Strict Causal Boundary (`CausalClaimBoundary`)**: `overlap_minutes_converted_to_share` is ALWAYS `False`, `auto_causal_estimation_blocked` is ALWAYS `True`, `unknown_mechanisms_retained` is ALWAYS `True`, and math contribution / statistical association / mechanism evidence / human confirmation / causal intervention remain strictly separated.
  - Register **`INVESTIGATION_EDITION_V4 = "tae.investigation/4.0.0"`** while keeping historical `"tae.investigation/2.0.0"` / `"evidence.interval_union/1"` and `"tae.graph/{2.0.0,2.2.0,3.0.0}"` 100% byte-identical for historical replay.
- **R-P4-4 (Three-Material Separation & Automatic Claim Pause / Definition Amendment Loop)**:
  - Strictly separate `(1) same_version_partition_completion`, `(2) late_arriving_evidence` (`new_known_at > prior_known_at`, updating hypotheses while preserving prior mathematical comparison), and `(3) cross_version_restatement` (`target_release_id != base_release_id`).
  - When investigation supports a definition/mapping defect (`is_definition_defect=True`), immediately emit a selective `ClaimPauseNotice` (pausing ONLY dependent records/claims while preserving unaffected records) and a cited `ModelingAmendmentProposal` routed back to modeling/governance (`stopping_reason="definition_amendment_required"`). Never silently auto-publish or mutate historical sealed records.
- **R-P4-5 (Three-Way Knowledge Diff, Selective Invalidation & Conditional Mechanism Templates)**:
  - `tsm/diff_v4.py` computes three-way diffs (`base` vs `local` vs `proposed`), detects conflicts without overwriting local exceptions, computes selective invalidation (`invalidated_record_ids` disjoint from `preserved_record_ids`), and seals `KnowledgeDiffPreview` with `diff_digest`.
  - `tae/mechanisms.py` manages approved conditional `MechanismTemplate`s (`never_default_conclusion=True`, `sanitized_no_client_facts=True`): templates ONLY inform candidate/action ranking when explicit preconditions match and NEVER default prior incidents onto new investigations.
- **R-P4-6 (Autonomous Dual-Model Investigation Agent, Host API, Offline Verify, SDK & Frontend UI)**:
  - `host/investigate_agent.py` drives bounded autonomous multi-round investigation with real LLM hypothesis/probe planning (compatible with DeepSeek `enable_thinking`/`none` AND local Qwen4), executing controlled read-only log probes, demonstrating **at least one genuine autonomous hypothesis redirection** (Hypothesis A falsified by closed-coverage evidence → autonomous pivot to Hypothesis B & verification), and generating cited `ModelingAmendmentProposal`s when definition defects are detected.
  - Host APIs (`/api/tally/v2/investigations/v4/*`, `/api/tally/v2/amendments/*`, `/api/tally/v2/mechanisms/*`) persist sealed `InvestigationPlanV4` envelopes, verify them **completely offline** (`zero business DB opens`), enforce strict `access.py` catalog masking, and expose TypeScript SDK + React UI (`InvestigationV4.tsx`) rendering hypothesis timeline, redirect chain, 4-condition coverage badges, claim pauses, three-way diffs, and non-causal / unknown-alternatives disclosures.
- **R-P4-7 (Zero Regression + 3-DB + Dual-Model Redirection Proof + Three-Way Separation)**:
  - All Phase 1 (`1,244`), Phase 2 (`560`), and Phase 3 (`846` → total `2,650`) core tests + byte-identical `81dd2e89`, `3951213c`, and `b3d232fe` offline replays remain 100% green.
  - Live 3-DB matrix (SQLite 3.49.1, PostgreSQL 18.6, MySQL 8.0.46) + live dual-model autonomous redirection proof (`deepseek-v4.1-flash-1214` + local `qwen/qwen4-35b-a3b`) + strict Author != R1 != R2 != Chief separation.

---

## Strict Phase 4 File Ownership (Exhaustive — Zero Overlap)

- **Chief Architect (Frozen — Workers MUST NOT edit!)**:
  - `backend/app/tally/v2_contracts/*`
  - `backend/app/tally/editions.py`
  - `backend/app/providers/factory.py`
  - `backend/tests/test_tally_v2_contracts.py`, `test_tally_v2_phase2_contracts.py`, `test_tally_v2_phase3_contracts.py`, `test_tally_v2_phase4_contracts.py`
  - `docs/tallygraph/tsm2/*`
- **Codex-P4-W1 (Dynamic Multi-Round Investigation Engine, Redirection, Three-Way Diff & Mechanism Templates)**:
  - Create: `backend/app/tally/tae/investigation_v4.py`, `backend/app/tally/tae/mechanisms.py`, `backend/app/tally/tsm/diff_v4.py`
  - Own (additive only; keep Phase 1–3 functions byte-identical): `backend/app/tally/tae/investigation.py`, `backend/app/tally/tae/drivers.py`
  - Tests: `backend/tests/test_tally_p4_investigation_engine.py`
- **Codex-P4-W2 (Controlled Read-Only Log/Event Connector & 4-Condition Closed-Coverage Gate on 3 DBs)**:
  - Create: `backend/app/tally/tse/log_connector.py`
  - Own (additive only; keep Phase 1–3 functions byte-identical): `backend/app/tally/tse/evidence.py`
  - Tests: `backend/tests/test_tally_p4_log_connector_3db.py`
- **Codex-P4-W3 (Autonomous Dual-Model Investigation Agent Loop)**:
  - Create: `backend/app/tally/host/investigate_agent.py`, `backend/app/tally/host/investigate_prompts.py`
  - Tests: `backend/tests/test_tally_p4_investigate_agent.py`
- **Codex-P4-W4 (Host Investigation V4 Service, Offline Verify, Amendments, Mechanism Store, API, SDK & Frontend UI)**:
  - Create: `backend/app/tally/host/investigation_v4.py`, `backend/app/tally/host/amendments.py`, `frontend/src/pages/tally/InvestigationV4.tsx`, `frontend/src/pages/tally/InvestigationV4.test.jsx`, `frontend/src/pages/tally/InvestigationV4.node.mjs`
  - Own (additive only): `backend/app/db/models_tally.py`, `backend/app/tally/host/{investigation.py, reports.py, records.py, actions.py, access.py, governance.py}`, `backend/app/api/tally.py`, `packages/sdk-ts/src/tally.ts`, `frontend/src/pages/tally/{index.tsx, api.ts, types.ts}`
  - Tests: `backend/tests/test_tally_p4_host_api_ui.py`
