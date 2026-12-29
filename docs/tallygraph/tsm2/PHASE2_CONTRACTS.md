# TallyGraph TSM 2.0 — Phase 2 Synchronized Contracts & Acceptance Redlines

**Branch**: `arch/tsm2-phase2` (branched cleanly from tag `tsm2-phase1-accepted@81dd2e89`; Phase 1 preserved worktrees `P`/`H3`/`L` remain 100% read-only untouched).  
**Frozen Contract Package**: `backend/app/tally/v2_contracts/` (`tsm_ir.py`, `tse_plan.py`, `host_storage.py`, `llm_protocol.py`, **`phase2_temporal.py`**).  
**Python Venv & Test Command**:
```bash
PYTHONPATH="$PWD/packages/harness/src:$PWD/backend" /Users/yilunjiang/llmplayground/backend/.venv/bin/python -m pytest backend/tests/<file>.py -v
```
**Dual-Model Verification Policy (A2)**:
- **Primary Live Model**: `openai_compatible` · `https://litellm.ike-data.com/v1` · `deepseek-v4.1-flash-1214` (`extra.reasoning_hint="enable_thinking"` or `"none"`, API key injected ONLY via runtime env var — NEVER committed to git or logs).
- **Control Regression Model**: Local LM Studio `qwen/qwen4-35b-a3b` (keyless).

---

## 8 Non-Negotiable Phase 2 Acceptance Redlines (`R-P2-1` ~ `R-P2-8`)

- **R-P2-1 (Multi-Role & Temporal Entity Relations — `EntityRelation` Runtime)**:
  - Lift static-only gate in `tse/planner_v2.py` to support `temporal_mode` in `{"static", "scd2_interval", "as_of"}`, multi-role joins of the same dimension table under distinct `edge_id`/`role`/`exposed_terms` (e.g., `order_dept` anchored at `fact_day` vs `current_dept` anchored at `period_end` or `as_of_date`), AND cross-source pinned dimension lookups (`to_source_id != fact.source_id`).
  - SCD-2 strictly enforces half-open intervals `[valid_from, valid_to)` (`valid_from <= anchor_day AND (valid_to IS NULL OR anchor_day < valid_to)`); when `known_at_col` is present with `as_of`, apply `known_at <= as_of` BEFORE interval lookup.
  - `as_of` dimension lookup filters `known_at <= as_of`, selects unique latest revision per key (failing closed on ties/overlaps), and respects `cancelled_col`.
  - Every temporal/multi-role join emits a verified `TemporalJoinProof` proving `joined_rows == input_fact_rows` (zero fan-out) and `overlap_violations == 0`.
- **R-P2-2 (Bi-Temporal Fact Restoration & Lifecycle Closure — `valid_time` × `known_at`)**:
  - Full runtime execution across SQLite, PostgreSQL 18, and MySQL 8 for `latest`, `increments` (strict `1..n` sequence continuity — gap or repeat fails closed with `revision_sequence`), `cancelled`, and `effective_view` combined with timezone-aware `as_of`.
  - Strict effective order (`implementation.md §2.3`): `known_at <= as_of` → revision closure → cancellation exclusion → business calendar day bucketing → temporal role lookup → shared population `P`.
  - Missing `known_at_column` when `as_of` is requested MUST fail closed (`unsupported_as_of`); never fabricate historical knowledge.
- **R-P2-3 (Rule Inheritance, Effective-Period Slicing & Zero-Data MDD Conflict Adjudication — `RuleLayer`)**:
  - Lift `rule_layers` blocker in `tse/planner_v2.py` via `tsm/rules.py` implementing `RuleCompiler` backed by `tsm/logic.py` MDD.
  - Enforce `implementation.md §2.4`: NO implicit priority/order override! Two active layers with overlapping effective windows and overlapping applicability domains that neither override each other (explicit `overrides`) nor are proven disjoint/equivalent by MDD MUST fail closed with a concrete `RuleConflictWitness`.
  - Explicit `overrides` replaces the ancestor ONLY on `child.applies_to ∩ child.effective`; outside that subdomain/window, parent constraints remain inherited.
  - Mid-period effective transitions compile into a gap-free `CompiledRuleSchedule` lowered into a single exact date-guarded `PredicateExpr` (single SQL pushdown pass, zero double counting).
- **R-P2-4 (Multi-Fact Alignment, Cross-Source Version Vector & Sparse Events — `AlignNode`)**:
  - Verified 2–3 fact execution (`output` + `plan` + `capacity`, or `orders` + `returns`) on SQLite, PostgreSQL 18, and MySQL 8: independent per-fact aggregation before `AlignNode` keyed alignment, strict `retain_parent_total=True`, `missing_group` (`unknown` vs `structural_zero`), one-sided entry/exit member pairing, and cross-fact L2/L3 assurance synthesis (distinguishing verified sparse zero-activity days from missing days).
  - Offline replay seals every fact's statement digest, `source_pin`, `TemporalJoinProof`, `CompiledRuleSchedule` digest, and `as_of`.
- **R-P2-5 (Phase 2 AI Active Learning — Multi-Role, Temporal & Rule-Conflict Probes)**:
  - Backward-compatible extension of `tsm/knowledge.py` & Host learning protocol so AI can propose `relations` (static / `scd2_interval` / `as_of`, `temporal_anchor`), fact lifecycle (`revision_mode`, `revision_column`, `cancelled_column`, `known_at_column`), `rule_layers`, and multi-fact formulas.
  - Add budgeted read-only probes `check_relation_cardinality` (`RelationProbeSpec`) and `check_temporal_coverage` (`TemporalProbeSpec`) so AI autonomously discovers role/attribution ambiguity (e.g., transaction-day dept vs period-end dept), SCD-2 overlaps, or rule conflicts, surfacing concrete `ConsequenceContrast` rows in `ReviewPacket` for low-friction human adjudication.
  - Zero human SQL/JOIN scripting required.
- **R-P2-6 (Bi-Temporal Restatement, Qualification Attribution & Multi-Fact C07 in TAE)**:
  - Implement `BiTemporalRestater` in `tae/version.py` (`restate_bitemporal`): decompose total delta across `(release_0 @ as_of_0) -> (release_1 @ as_of_1)` into exact rational `data_revision_delta` + `qualification_and_rule_delta` with zero silent residual, surfacing `uncertain_items` when history or common domain is missing.
  - Full C07 multi-fact formula decomposition and multi-role dimension drilldown (`C05`/`C06`/`C07`) preserving parent totals and post-attribution display mask `D` (`hidden_net`).
- **R-P2-7 (Zero Phase 1 Regression + Real 3-DB + Dual-Model Proof)**:
  - All Phase 1 tests (1,240+) remain 100% green.
  - Real SQLite + PostgreSQL 18 + MySQL 8 execution proof for SCD-2 multi-role, bi-temporal `as_of` + `latest`/`increments`/`cancelled`, mid-period `RuleLayer` split + MDD conflict rejection, and 2–3 fact `AlignNode` + C07.
  - Dual-model live proof: primary `deepseek-v4.1-flash-1214` (`https://litellm.ike-data.com/v1`) discovering a real role/temporal attribution difference end-to-end (proposal → blind verify → `ConsequenceContrast` → signed L2/L3 publish → bi-temporal restatement), plus local `qwen/qwen4-35b-a3b` control regression (0 fatal 422s).
- **R-P2-8 (Three-Way Separation of Powers)**:
  - Author Codex != Adversarial Reviewer Codex (`R1`/`R1b`) != Independent Final Acceptance Codex (`R2`) != Chief Architect Gate.

---

## Strict Phase 2 File Ownership (Exhaustive — Zero Overlap)

- **Codex-P2-W1 (TSM Rule Compiler + MDD Conflict Witness + Bi-Temporal & Multi-Fact TAE)**:
  - Create `backend/app/tally/tsm/rules.py` (`RuleCompiler`, `detect_conflicts`, `compile_schedule`, piecewise `PredicateExpr` lowering via `tsm/logic.py` MDD).
  - Own: `backend/app/tally/tsm/{logic.py, ir.py, glossary.py, identity.py, capabilities.py, evaluation.py}`, `backend/app/tally/tae/{version.py, analysis.py, formula.py, contributions.py, requirements.py}`.
  - Tests: `backend/tests/test_tally_p2_tsm_rules_tae.py`.
- **Codex-P2-W2 (TSE Temporal/Multi-Role Joins + Bi-Temporal Lifecycle + RuleLayer Lowering + Multi-Fact Align & Assurance)**:
  - Own: `backend/app/tally/tse/{planner_v2.py, pushdown.py, executor_v2.py, assurance.py, database.py, aggregate.py, facts.py, planning.py, rollup.py}`.
  - Tests: `backend/tests/test_tally_p2_tse_temporal_multifact.py`.
- **Codex-P2-W3 (AI Active Learning 2.2: Role/Temporal/RuleLayer Proposals, Probes & Dual-Model Wire)**:
  - Own: `backend/app/tally/tsm/knowledge.py`, `backend/app/tally/host/{learn_tasks.py, learn_native.py, learn_output.py, learn_guard_reads.py, learn_guard_models.py, active_learning.py, learn_inquiry.py, learn_reextract.py, learn_protocol.py}`.
  - Tests: `backend/tests/test_tally_p2_active_learning.py`.
- **Codex-P2-W4 (Host Governance, Bi-Temporal Restatement API, ReviewPacket Contrasts & Frontend UI)**:
  - Own: `backend/app/tally/host/{learning.py, learning_events.py, learn_registration.py, learn_signing.py, learn_completeness.py, learn_dispositions.py, trials.py, governance.py, service.py, revision.py, actions.py, records.py, probing.py, access.py}`, `backend/app/api/tally.py`, `packages/sdk-ts/src/tally.ts`, `frontend/src/pages/tally/*`.
  - Tests: `backend/tests/test_tally_p2_host_bitemporal_ui.py`.

## Cross-Lane Merge Order & Boundary Rules
1. **Batch 1**: Merge R1-approved `P2-W1` (TSM rules/MDD + TAE) → rebase/verify `P2-W2` (TSE temporal joins + RuleLayer lowering + multi-fact) against `P2-W1` → R1b-approved merge `P2-W2`.
2. **Batch 2**: Rebase/verify `P2-W3` (Active Learning probes/proposals) + `P2-W4` (Host/API/UI bi-temporal restatement) against merged `P2-W1+W2` → R1/R1b-approved merge.
3. **Final Integration & Acceptance**: `Codex-P2-Glue` wires end-to-end flows + full Phase 1+2 regression → R1 review → `Codex-R2` independent 3-DB + Dual-Model (`deepseek-v4.1-flash-1214` + `qwen/qwen4-35b-a3b`) final acceptance.
